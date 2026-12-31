use anyhow::{Context, Result, anyhow};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::PathBuf;
use std::time::Instant;

use crate::client::SolverClient;
use crate::dataset::DatasetFile;
use crate::evaluator::{RunConfig, run_benchmark_with_persistent_client_and_reuse};
use crate::mission::dataset::MissionDatasetFile;
use crate::mission::sweep::{
    CosmicSweepConfig, run_cosmic_sweep_with_persistent_client_and_meta,
};
use crate::sim::OrbModelOverride;

/// Startup configuration for `bench-runner --mode worker-loop`.
#[derive(Debug, Clone)]
pub struct WorkerLoopConfig {
    pub solver_cmd: String,
    pub threads: usize,
    pub budget_ms: u64,
    pub macro_budget_ms: u64,
    pub max_sims: Option<u64>,
    pub seed: u64,
    pub solver_args: Value,
    pub hello_timeout_ms: u64,
    pub prepare_timeout_ms: u64,
    pub step_timeout_grace_ms: u64,
    pub macro_timeout_grace_ms: u64,
    pub sample_interval_ms: u64,
    pub pin_cores: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum WorkerTask {
    RecipeChunk {
        task_id: String,
        dataset: PathBuf,
        profile: String,
        solver_id: String,
        solver_label: String,
        #[serde(default = "default_ep_normal")]
        episodes_normal: usize,
        #[serde(default = "default_ep_expert")]
        episodes_expert: usize,
        #[serde(default)]
        only_recipes: Option<Vec<String>>,
        #[serde(default)]
        episode_range: Option<[usize; 2]>,
        #[serde(default = "default_max_steps")]
        max_steps: u16,
        #[serde(default)]
        orb_model_override: OrbModelOverride,
        #[serde(default)]
        env_salt: Option<u64>,
        #[serde(default)]
        budget_ms: Option<u64>,
        #[serde(default)]
        macro_budget_ms: Option<u64>,
        #[serde(default)]
        prepare_timeout_ms: Option<u64>,
        #[serde(default)]
        step_timeout_grace_ms: Option<u64>,
        #[serde(default)]
        macro_timeout_grace_ms: Option<u64>,
        #[serde(default)]
        duty_charge_cap: Option<u8>,
        #[serde(default)]
        reuse_macro_from: Option<PathBuf>,
        #[serde(default)]
        reused_macro_meta: Option<PathBuf>,
        out: PathBuf,
    },
    SweepCase {
        task_id: String,
        mission_dataset: PathBuf,
        profile: String,
        solver_id: String,
        solver_label: String,
        #[serde(default = "default_ep_sweep")]
        episodes: usize,
        #[serde(default)]
        only_missions: Option<Vec<String>>,
        #[serde(default)]
        only_recipes: Option<Vec<String>>,
        #[serde(default)]
        only_cases: Option<Vec<String>>,
        #[serde(default = "default_max_steps")]
        max_steps: u16,
        #[serde(default)]
        orb_model_override: OrbModelOverride,
        #[serde(default)]
        env_salt: Option<u64>,
        #[serde(default)]
        budget_ms: Option<u64>,
        #[serde(default)]
        macro_budget_ms: Option<u64>,
        #[serde(default)]
        prepare_timeout_ms: Option<u64>,
        #[serde(default)]
        step_timeout_grace_ms: Option<u64>,
        #[serde(default)]
        macro_timeout_grace_ms: Option<u64>,
        #[serde(default)]
        reuse_macro_from: Option<PathBuf>,
        #[serde(default)]
        reused_macro_meta: Option<PathBuf>,
        out: PathBuf,
    },
    Shutdown,
}

fn default_ep_normal() -> usize {
    30
}
fn default_ep_expert() -> usize {
    200
}
fn default_ep_sweep() -> usize {
    50
}
fn default_max_steps() -> u16 {
    250
}

#[derive(Debug, Serialize)]
struct WorkerReply {
    task_id: String,
    ok: bool,
    wall_ms: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
}

fn write_atomic_json<T: Serialize>(out: &PathBuf, value: &T) -> Result<()> {
    if let Some(parent) = out.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent)?;
    }
    let tmp = out.with_extension(format!("json.tmp.{}", std::process::id()));
    {
        let file = fs::File::create(&tmp)?;
        let mut writer = io::BufWriter::new(file);
        serde_json::to_writer(&mut writer, value)?;
        writer.flush()?;
    }
    fs::rename(&tmp, out)?;
    Ok(())
}

/// Long-lived NDJSON worker loop: keeps one warm adapter process across multiple `recipe_chunk`
/// and `sweep_case` tasks, resets `/proc/<pid>/clear_refs = 5` (`VmHWM`) between tasks, and
/// automatically tears down (`kill_tree`) and respawns the adapter on any task error.
pub fn run_worker_loop(cfg: &WorkerLoopConfig) -> Result<()> {
    let stdin = io::stdin();
    let mut stdout = io::BufWriter::new(io::stdout());
    let mut persistent_client: Option<SolverClient> = None;
    let mut single_datasets: HashMap<PathBuf, DatasetFile> = HashMap::new();
    let mut mission_datasets: HashMap<PathBuf, MissionDatasetFile> = HashMap::new();

    for line_res in stdin.lock().lines() {
        let line = line_res.context("failed reading worker-loop stdin")?;
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let task: WorkerTask = match serde_json::from_str(trimmed) {
            Ok(t) => t,
            Err(e) => {
                let rep = WorkerReply {
                    task_id: String::new(),
                    ok: false,
                    wall_ms: 0.0,
                    error: Some(format!("invalid task JSON: {e}")),
                };
                serde_json::to_writer(&mut stdout, &rep)?;
                stdout.write_all(b"\n")?;
                stdout.flush()?;
                continue;
            }
        };

        let t0 = Instant::now();
        match task {
            WorkerTask::Shutdown => {
                if let Some(c) = persistent_client.take() {
                    c.shutdown();
                }
                let rep = WorkerReply {
                    task_id: "shutdown".to_string(),
                    ok: true,
                    wall_ms: t0.elapsed().as_secs_f64() * 1000.0,
                    error: None,
                };
                serde_json::to_writer(&mut stdout, &rep)?;
                stdout.write_all(b"\n")?;
                stdout.flush()?;
                break;
            }
            WorkerTask::RecipeChunk {
                task_id,
                dataset,
                profile,
                solver_id,
                solver_label,
                episodes_normal,
                episodes_expert,
                only_recipes,
                episode_range,
                max_steps,
                orb_model_override,
                env_salt,
                budget_ms,
                macro_budget_ms,
                prepare_timeout_ms,
                step_timeout_grace_ms,
                macro_timeout_grace_ms,
                duty_charge_cap,
                reuse_macro_from,
                reused_macro_meta,
                out,
            } => {
                let res = (|| -> Result<()> {
                    if !single_datasets.contains_key(&dataset) {
                        let loaded = DatasetFile::load(&dataset)?;
                        single_datasets.insert(dataset.clone(), loaded);
                    }
                    let ds = single_datasets.get(&dataset).unwrap();
                    let ep_rng = match episode_range {
                        Some([s, e]) if s < e => Some((s, e)),
                        Some([s, e]) => {
                            return Err(anyhow!("invalid episode_range [{s}, {e}]"));
                        }
                        None => None,
                    };
                    let run_cfg = RunConfig {
                        dataset_path: dataset.clone(),
                        profile,
                        solver_cmd: cfg.solver_cmd.clone(),
                        solver_id,
                        solver_label,
                        episodes_normal,
                        episodes_expert,
                        budget_ms: budget_ms.unwrap_or(cfg.budget_ms),
                        macro_budget_ms: macro_budget_ms.unwrap_or(cfg.macro_budget_ms),
                        prepare_timeout_ms: prepare_timeout_ms.unwrap_or(cfg.prepare_timeout_ms),
                        step_timeout_grace_ms: step_timeout_grace_ms
                            .unwrap_or(cfg.step_timeout_grace_ms),
                        macro_timeout_grace_ms: macro_timeout_grace_ms
                            .unwrap_or(cfg.macro_timeout_grace_ms),
                        hello_timeout_ms: cfg.hello_timeout_ms,
                        threads: cfg.threads,
                        max_sims: cfg.max_sims,
                        seed: cfg.seed,
                        solver_args: cfg.solver_args.clone(),
                        isolate_per_recipe: false,
                        only_recipes,
                        max_steps,
                        sample_interval_ms: cfg.sample_interval_ms,
                        force_specialist: false,
                        condition_model_override: None,
                        env_salt,
                        random_env_salt: false,
                        orb_model_override,
                        duty_charge_cap,
                        pin_cores: cfg.pin_cores.clone(),
                        episode_range: ep_rng,
                    };
                    let report = run_benchmark_with_persistent_client_and_reuse(
                        &run_cfg,
                        ds,
                        &mut persistent_client,
                        true,
                        reuse_macro_from.as_deref(),
                        reused_macro_meta.as_deref(),
                    )?;
                    write_atomic_json(&out, &report)?;
                    Ok(())
                })();

                let rep = match res {
                    Ok(()) => WorkerReply {
                        task_id,
                        ok: true,
                        wall_ms: t0.elapsed().as_secs_f64() * 1000.0,
                        error: None,
                    },
                    Err(e) => {
                        if let Some(mut c) = persistent_client.take() {
                            c.kill_tree();
                        }
                        WorkerReply {
                            task_id,
                            ok: false,
                            wall_ms: t0.elapsed().as_secs_f64() * 1000.0,
                            error: Some(format!("{e:#}")),
                        }
                    }
                };
                serde_json::to_writer(&mut stdout, &rep)?;
                stdout.write_all(b"\n")?;
                stdout.flush()?;
            }
            WorkerTask::SweepCase {
                task_id,
                mission_dataset,
                profile,
                solver_id,
                solver_label,
                episodes,
                only_missions,
                only_recipes,
                only_cases,
                max_steps,
                orb_model_override,
                env_salt,
                budget_ms,
                macro_budget_ms,
                prepare_timeout_ms,
                step_timeout_grace_ms,
                macro_timeout_grace_ms,
                reuse_macro_from,
                reused_macro_meta,
                out,
            } => {
                let res = (|| -> Result<()> {
                    if !mission_datasets.contains_key(&mission_dataset) {
                        let loaded = MissionDatasetFile::load(&mission_dataset)?;
                        mission_datasets.insert(mission_dataset.clone(), loaded);
                    }
                    let ds = mission_datasets.get(&mission_dataset).unwrap();
                    let sw_cfg = CosmicSweepConfig {
                        mission_dataset_path: mission_dataset.clone(),
                        profile,
                        solver_cmd: cfg.solver_cmd.clone(),
                        solver_id,
                        solver_label,
                        episodes,
                        budget_ms: budget_ms.unwrap_or(cfg.budget_ms),
                        macro_budget_ms: macro_budget_ms.unwrap_or(cfg.macro_budget_ms),
                        prepare_timeout_ms: prepare_timeout_ms.unwrap_or(cfg.prepare_timeout_ms),
                        step_timeout_grace_ms: step_timeout_grace_ms
                            .unwrap_or(cfg.step_timeout_grace_ms),
                        macro_timeout_grace_ms: macro_timeout_grace_ms
                            .unwrap_or(cfg.macro_timeout_grace_ms),
                        hello_timeout_ms: cfg.hello_timeout_ms,
                        threads: cfg.threads,
                        max_sims: cfg.max_sims,
                        seed: cfg.seed,
                        solver_args: cfg.solver_args.clone(),
                        isolate_per_case: false,
                        only_missions,
                        only_recipes,
                        only_cases,
                        max_steps,
                        sample_interval_ms: cfg.sample_interval_ms,
                        force_specialist: false,
                        condition_model_override: None,
                        env_salt,
                        random_env_salt: false,
                        orb_model_override,
                        pin_cores: cfg.pin_cores.clone(),
                        reuse_macro_from,
                    };
                    let report = run_cosmic_sweep_with_persistent_client_and_meta(
                        &sw_cfg,
                        ds,
                        &mut persistent_client,
                        true,
                        reused_macro_meta.as_deref(),
                    )?;
                    write_atomic_json(&out, &report)?;
                    Ok(())
                })();

                let rep = match res {
                    Ok(()) => WorkerReply {
                        task_id,
                        ok: true,
                        wall_ms: t0.elapsed().as_secs_f64() * 1000.0,
                        error: None,
                    },
                    Err(e) => {
                        if let Some(mut c) = persistent_client.take() {
                            c.kill_tree();
                        }
                        WorkerReply {
                            task_id,
                            ok: false,
                            wall_ms: t0.elapsed().as_secs_f64() * 1000.0,
                            error: Some(format!("{e:#}")),
                        }
                    }
                };
                serde_json::to_writer(&mut stdout, &rep)?;
                stdout.write_all(b"\n")?;
                stdout.flush()?;
            }
        }
    }

    if let Some(c) = persistent_client.take() {
        c.shutdown();
    }
    Ok(())
}
