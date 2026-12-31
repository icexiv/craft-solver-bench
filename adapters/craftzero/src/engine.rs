use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Once, OnceLock};
use std::time::Instant;

use anyhow::{Result, bail};
use craftzero_core::{
    ALL_ACTIONS, Action, ScenarioOracle, SimContext, SimContextKey, SimState, SolveOptions,
    SolverDiskCache, legal_action_mask,
};
use craftzero_nn::{NeuralBackend, NeuralEvaluator, SafetensorsMlp};
use craftzero_search::{
    HandoffConfig, SearchConfig, SearchTuning, StochasticMCTS, StrictHandoffController,
    TableFreeHandoffController, fixed_advice, oracle_without_tables, robust_dominated,
    solve_table_free_opening_certificate,
};
use rand::SeedableRng;
use rand::rngs::StdRng;
use serde::{Deserialize, Serialize};

use crate::protocol::{
    EpisodeEndRequest, EpisodeEndResponse, EpisodeStartRequest, EpisodeStartResponse,
    HelloRequest, HelloResponse, StepRequest, StepResponse, all_canonical_action_names,
    build_sim_context, format_output_action, map_step_state,
};

const MIB: u64 = 1024 * 1024;
const TABLE_FREE_SLOT_BYTES: u64 = 4 * MIB;
pub const DEFAULT_TABLE_FREE_CACHE_SLOTS: u64 = 128;
/// Matches upstream `TABLE_FREE_OPENING_MIN_NODES` in `craftzero-search::session` and `craftzero-bench::study`.
const TABLE_FREE_OPENING_MIN_NODES: u64 = 400_000;
const TABLE_FREE_CERT_CACHE_VERSION: u32 = 1;

static TEMP_FILE_COUNTER: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Serialize, Deserialize)]
struct OpeningCertDiskEntry {
    version: u32,
    key_hash: String,
    opening_nodes: u64,
    step_penalty_bits: u64,
    opening_route: Option<Vec<u8>>,
}

struct TableFreeOpeningDiskCache {
    dir: PathBuf,
}

impl TableFreeOpeningDiskCache {
    fn new(cache_dir: &Path) -> Self {
        Self {
            dir: cache_dir.join("tf_opening_v1"),
        }
    }

    fn key_hash_hex(key: &SimContextKey, opening_nodes: u64, step_penalty_bits: u64) -> String {
        struct DualHasher {
            h1: u64,
            h2: u64,
        }
        impl DualHasher {
            fn new() -> Self {
                Self {
                    h1: 0xcbf2_9ce4_8422_2325,
                    h2: 0x1000_0000_01b3_9e37,
                }
            }
            #[inline]
            fn write_bytes(&mut self, bytes: &[u8]) {
                for &b in bytes {
                    self.h1 ^= u64::from(b);
                    self.h1 = self.h1.wrapping_mul(0x0000_0100_0000_01b3);
                    self.h2 = self
                        .h2
                        .wrapping_add(u64::from(b).wrapping_mul(0x9e37_79b9_7f4a_7c15));
                    self.h2 = self.h2.rotate_left(13).wrapping_mul(0xbf58_476d_1ce4_e5b9);
                }
            }
            #[inline]
            fn write_u8(&mut self, v: u8) {
                self.write_bytes(&[v]);
            }
            #[inline]
            fn write_bool(&mut self, v: bool) {
                self.write_u8(u8::from(v));
            }
            #[inline]
            fn write_i32(&mut self, v: i32) {
                self.write_bytes(&v.to_le_bytes());
            }
            #[inline]
            fn write_u32(&mut self, v: u32) {
                self.write_bytes(&v.to_le_bytes());
            }
            #[inline]
            fn write_u64(&mut self, v: u64) {
                self.write_bytes(&v.to_le_bytes());
            }
            #[inline]
            fn finish(self) -> (u64, u64) {
                let mut a = self.h1 ^ (self.h1 >> 30);
                a = a.wrapping_mul(0xbf58_476d_1ce4_e5b9);
                a = (a ^ (a >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
                a ^= a >> 31;

                let mut b = self.h2 ^ (self.h2 >> 30);
                b = b.wrapping_mul(0x94d0_49bb_1331_11eb);
                b = (b ^ (b >> 27)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
                b ^= b >> 31;
                (a, b)
            }
        }

        let mut h = DualHasher::new();
        h.write_u32(TABLE_FREE_CERT_CACHE_VERSION);
        h.write_i32(key.craftsmanship);
        h.write_i32(key.control);
        h.write_i32(key.cp);
        h.write_u8(key.level);
        h.write_bool(key.specialist);
        h.write_i32(key.delineations);
        match key.recipe_id {
            Some(rid) => {
                h.write_u8(1);
                h.write_u32(rid);
            }
            None => h.write_u8(0),
        }
        h.write_i32(key.progress);
        h.write_i32(key.quality);
        h.write_i32(key.durability);
        h.write_i32(key.base_progress);
        h.write_i32(key.base_quality);
        h.write_u8(key.job_level);
        h.write_bool(key.is_expert);
        h.write_u32(key.conditions_flag);
        h.write_u64(key.condition_version.len() as u64);
        h.write_bytes(key.condition_version.as_bytes());
        for bits in key.condition_probs_bits {
            h.write_u64(bits);
        }
        h.write_bool(key.force_normal);
        h.write_u32(key.decision_delay_us);
        h.write_bool(key.manipulation);
        h.write_bool(key.splendorous_buff);
        h.write_u8(key.stellar_steady_hand_charges);
        h.write_i32(key.starting_quality);
        h.write_i32(key.target_quality);
        h.write_i32(key.max_steps);
        h.write_u64(opening_nodes);
        h.write_u64(step_penalty_bits);
        let (hi, lo) = h.finish();
        format!("{hi:016x}{lo:016x}")
    }

    fn get(
        &self,
        key: &SimContextKey,
        opening_nodes: u64,
        step_penalty: f64,
    ) -> Option<Option<Vec<Action>>> {
        let step_penalty_bits = step_penalty.to_bits();
        let hex = Self::key_hash_hex(key, opening_nodes, step_penalty_bits);
        let path = self.dir.join(format!("{hex}.json"));
        let bytes = std::fs::read(&path).ok()?;
        let entry: OpeningCertDiskEntry = serde_json::from_slice(&bytes).ok()?;
        if entry.version != TABLE_FREE_CERT_CACHE_VERSION
            || entry.key_hash != hex
            || entry.opening_nodes != opening_nodes
            || entry.step_penalty_bits != step_penalty_bits
        {
            return None;
        }
        let route = match entry.opening_route {
            None => None,
            Some(indices) => {
                let mut actions = Vec::with_capacity(indices.len());
                for idx in indices {
                    actions.push(*ALL_ACTIONS.get(idx as usize)?);
                }
                Some(actions)
            }
        };
        Some(route)
    }

    fn put(
        &self,
        key: &SimContextKey,
        opening_nodes: u64,
        step_penalty: f64,
        route: Option<&[Action]>,
    ) {
        if std::fs::create_dir_all(&self.dir).is_err() {
            return;
        }
        let step_penalty_bits = step_penalty.to_bits();
        let hex = Self::key_hash_hex(key, opening_nodes, step_penalty_bits);
        let final_path = self.dir.join(format!("{hex}.json"));
        let seq = TEMP_FILE_COUNTER.fetch_add(1, Ordering::Relaxed);
        let tmp_path = self
            .dir
            .join(format!(".{hex}.{}.{seq}.tmp", std::process::id()));
        let entry = OpeningCertDiskEntry {
            version: TABLE_FREE_CERT_CACHE_VERSION,
            key_hash: hex,
            opening_nodes,
            step_penalty_bits,
            opening_route: route.map(|acts| acts.iter().map(|&a| a as u8).collect()),
        };
        let Ok(payload) = serde_json::to_vec(&entry) else {
            return;
        };
        if std::fs::write(&tmp_path, payload).is_ok() {
            if std::fs::rename(&tmp_path, &final_path).is_err() {
                let _ = std::fs::remove_file(&tmp_path);
            }
        } else {
            let _ = std::fs::remove_file(&tmp_path);
        }
    }
}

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

/// Conservative pre-allocation byte estimate for a legacy `ScenarioOracle` with Raphael tables.
fn estimate_oracle_bytes(
    ssh_charges: u8,
    is_expert: bool,
    specialist: bool,
    max_cp: u16,
    max_durability: u16,
) -> u64 {
    if is_expert && (specialist || max_cp >= 700) {
        match ssh_charges {
            0 => {
                if specialist && max_cp >= 700 {
                    2000 * MIB
                } else {
                    1800 * MIB
                }
            }
            1 => {
                if specialist {
                    2600 * MIB
                } else {
                    2400 * MIB
                }
            }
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

enum SessionHandoff {
    Off,
    Strict(Box<StrictHandoffController>),
    TableFree(Box<TableFreeHandoffController>),
}

impl SessionHandoff {
    fn reset(&mut self) {
        match self {
            Self::Off => {}
            Self::Strict(c) => c.reset(),
            Self::TableFree(c) => c.reset(),
        }
    }

    fn advise(&mut self, state: &SimState, oracle: &ScenarioOracle) -> Option<Action> {
        match self {
            Self::Off => None,
            Self::Strict(c) => c.advise(state, oracle),
            Self::TableFree(c) => c.advise(state, oracle),
        }
    }
}

struct LiveSession {
    episode_id: String,
    mcts: Option<StochasticMCTS>,
    handoff: SessionHandoff,
    rng: StdRng,
    step_base: Option<i32>,
    last_state: Option<SimState>,
    last_action: Option<Action>,
}

pub struct CraftZeroAdapter {
    backend: Arc<SafetensorsMlp>,
    is_legacy_v4: bool,
    sims: usize,
    sims_from_cli: bool,
    table_free: bool,
    table_free_nodes: u64,
    threads: usize,
    force_threads: bool,
    base_seed: u64,
    step_penalty: f64,
    handoff_cfg: HandoffConfig,
    disk_cache: Option<SolverDiskCache>,
    table_free_cert_cache: Option<TableFreeOpeningDiskCache>,
    /// Memory-budgeted LRU `ScenarioOracle` cache (slot-budgeted in table-free mode; MiB-budgeted in table mode).
    oracle_cache: BudgetedLruCache<SimContextKey, CachedScenario>,
    live_session: Option<LiveSession>,
}

impl CraftZeroAdapter {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        weights_path: &Path,
        sims_cli: Option<usize>,
        table_free_cli: Option<bool>,
        table_free_nodes: u64,
        table_free_cache_slots: u64,
        threads_cli: Option<usize>,
        force_threads: bool,
        oracle_cache_mib: u64,
        cache_dir: Option<&Path>,
    ) -> Result<Self> {
        let mlp = SafetensorsMlp::load(weights_path)?;
        let info = mlp.model_info();
        let step_penalty = info.step_penalty;
        let is_legacy_v4 = info.schema == "cz-v4.1";
        // Auto-select table-free mode for cz-policy-v2 / cz-policy-v1; keep table mode for legacy cz-v4.1.
        let table_free = table_free_cli.unwrap_or(!is_legacy_v4);
        if is_legacy_v4 && table_free {
            bail!(
                "--table-free true is incompatible with legacy cz-v4.1 (encoder C requires Raphael tables)"
            );
        }
        let default_sims = sims_cli.unwrap_or(if is_legacy_v4 { 192 } else { 512 });
        let default_threads = threads_cli.unwrap_or(if table_free { 1 } else { 4 }).max(1);
        let disk_cache = if table_free {
            None
        } else {
            cache_dir.map(|d| SolverDiskCache::new(d.to_path_buf(), 2048))
        };
        let table_free_cert_cache = if table_free {
            cache_dir.map(TableFreeOpeningDiskCache::new)
        } else {
            None
        };
        let handoff_cfg = if is_legacy_v4 {
            HandoffConfig::default()
        } else {
            HandoffConfig::for_serve()
        };
        if !table_free && force_threads {
            ensure_global_rayon_cap(default_threads, true);
        }
        let cache_budget_bytes = if table_free {
            TABLE_FREE_SLOT_BYTES.saturating_mul(table_free_cache_slots)
        } else {
            oracle_cache_mib.saturating_mul(MIB)
        };
        Ok(Self {
            backend: Arc::new(mlp),
            is_legacy_v4,
            sims: default_sims,
            sims_from_cli: sims_cli.is_some(),
            table_free,
            table_free_nodes,
            threads: default_threads,
            force_threads,
            base_seed: 42,
            step_penalty,
            handoff_cfg,
            disk_cache,
            table_free_cert_cache,
            oracle_cache: BudgetedLruCache::new(cache_budget_bytes),
            live_session: None,
        })
    }

    pub fn handle_hello(&mut self, req: HelloRequest) -> HelloResponse {
        if !self.sims_from_cli
            && let Some(ms) = req.max_sims
        {
            let prev_sims = self.sims;
            self.sims = ms;
            if prev_sims == 0 && self.sims > 0 {
                // Cached scenarios prepared under sims=0 skipped opening certificates.
                self.oracle_cache.clear();
            }
        }
        if !self.force_threads
            && let Some(t) = req.threads
            && t >= 1
        {
            self.threads = t;
        }
        if !self.table_free {
            ensure_global_rayon_cap(self.threads, self.force_threads);
        }
        if let Some(seed) = req.seed {
            self.base_seed = seed;
        }

        let info = self.backend.model_info();
        let mode_suffix = if self.table_free { ", table-free" } else { "" };
        HelloResponse {
            ok: true,
            req_id: req.req_id,
            solver_id: "craftzero".to_string(),
            solver_name: format!(
                "CraftZero ({}, sims={}{mode_suffix})",
                info.model_name, self.sims
            ),
            mode: "step",
            device: "cpu",
            supported_actions: all_canonical_action_names(),
            version: format!("2.0.0+{}", info.schema),
            capabilities: crate::protocol::HelloCapabilities {
                mission_context: false,
                time_budget_aware: false,
                supports_stellar_steady_hand: true,
                supports_material_miracle: "bool_only",
                macro_reads_good_bonus: true,
                timing_sensitive: false,
                compute_profile: "memory_heavy",
                memory_profile: if self.table_free { "low" } else { "high" },
                prefers_isolated_process: !self.table_free,
            },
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
        } else if self.table_free {
            self.oracle_cache
                .evict_before_alloc(TABLE_FREE_SLOT_BYTES, 0);
            let t0 = Instant::now();
            let oracle = match oracle_without_tables(ctx.clone(), self.step_penalty) {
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
            // Pure-net mode (sims == 0) skips handoff and opening certificate search entirely.
            let opening_route = if self.sims > 0 {
                let opening_nodes = self.table_free_nodes.max(TABLE_FREE_OPENING_MIN_NODES);
                if let Some(cached) = self
                    .table_free_cert_cache
                    .as_ref()
                    .and_then(|c| c.get(&new_key, opening_nodes, self.step_penalty))
                {
                    cached
                } else {
                    let computed =
                        solve_table_free_opening_certificate(&ctx, &oracle, opening_nodes);
                    if let Some(c) = self.table_free_cert_cache.as_ref() {
                        c.put(
                            &new_key,
                            opening_nodes,
                            self.step_penalty,
                            computed.as_deref(),
                        );
                    }
                    computed
                }
            } else {
                None
            };
            let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;

            self.oracle_cache.insert(
                new_key,
                CachedScenario {
                    ctx,
                    oracle,
                    opening_route,
                },
                TABLE_FREE_SLOT_BYTES,
            );
            (elapsed_ms * 1000.0).round() / 1000.0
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
            let opening_route = if self.sims > 0 {
                compute_opening_certificate(&ctx, &oracle, &self.handoff_cfg)
            } else {
                None
            };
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
        let (mcts, handoff) = if self.sims == 0 {
            (None, SessionHandoff::Off)
        } else {
            let mut search_cfg = SearchConfig::for_serve(self.sims, self.step_penalty);
            if self.is_legacy_v4 {
                // Keep legacy cz-v4.1 search behavior cleanly isolated from v8-tablefree-default.
                search_cfg.tuning = SearchTuning::default();
            } else if self.table_free {
                search_cfg.tuning.table_free = true;
                search_cfg.tuning.table_free_handoff_nodes = Some(self.table_free_nodes);
            } else {
                // cz-policy-v1/v2 with Raphael tables: keep horizon gate, co_root_passthrough, esc_soft.
                search_cfg.tuning.table_free = false;
                search_cfg.tuning.table_free_handoff_nodes = None;
            }
            let mcts = StochasticMCTS::new(scenario.ctx.clone(), search_cfg);
            let handoff = if self.table_free {
                SessionHandoff::TableFree(Box::new(TableFreeHandoffController::new(
                    scenario.ctx.clone(),
                    self.handoff_cfg,
                    self.table_free_nodes,
                    scenario.opening_route.clone(),
                )))
            } else {
                SessionHandoff::Strict(Box::new(StrictHandoffController::new(
                    scenario.ctx.clone(),
                    self.handoff_cfg,
                    None,
                    scenario.opening_route.clone(),
                )))
            };
            (Some(mcts), handoff)
        };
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
            if let Some(mcts) = session.mcts.as_mut() {
                mcts.reset();
            }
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

        // Pure-net zero-search path (sims == 0, matching upstream `craftzero-bench` `Mode::Pure`):
        // NeuralEvaluator + legal_action_mask argmax directly (no FinishSolver safe mask, no handoff).
        let (chosen_action, iterations) = if self.sims == 0 {
            let Some(act) =
                select_pure_net_action(self.backend.as_ref(), &scenario.oracle, &sim_state)
            else {
                return StepResponse {
                    req_id: req.req_id,
                    ok: false,
                    action: None,
                    solve_wall_us: t0.elapsed().as_micros() as u64,
                    iterations: 0,
                    error: Some("no legal action available in pure-net mode".to_string()),
                };
            };
            session.last_state = Some(sim_state);
            session.last_action = Some(act);
            (act, 0usize)
        }
        // 2. O(1) fixed opener (TrainedEye) & deterministic post-target finish
        else if let Some((act, _origin)) =
            fixed_advice(&sim_state, &scenario.ctx, &scenario.oracle)
        {
            session.last_state = Some(sim_state);
            session.last_action = Some(act);
            (act, 0usize)
        }
        // 3. Deterministic lock-win MPC handoff (TableFreeHandoffController in v2 / StrictHandoffController in legacy)
        else if let Some(act) = session.handoff.advise(&sim_state, &scenario.oracle) {
            if let Some(mcts) = session.mcts.as_mut() {
                mcts.reset();
            }
            session.last_state = Some(sim_state);
            session.last_action = Some(act);
            (act, 0usize)
        }
        // 4. Gumbel Chance-Node MCTS with cross-step tree reuse
        else {
            let mcts = session.mcts.as_mut().expect("mcts initialized when sims > 0");
            let pref_act = observed_action.or(session.last_action);
            let same_root = session.last_state == Some(sim_state)
                && mcts
                    .root
                    .is_some_and(|r| mcts.arena.decisions[r].state == sim_state);
            if !same_root && !mcts.advance_root_any(sim_state, pref_act, None, true) {
                mcts.reset();
            }

            match mcts.try_search(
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
        // Release per-episode MCTS tree & handoff state while retaining the cached ScenarioOracle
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

/// Pure-net zero-search action selection (`sims == 0`, matching upstream `craftzero-bench` `Mode::Pure`):
/// evaluate policy via `NeuralEvaluator` and take argmax over `legal_action_mask` directly
/// (no `FinishSolver` safe mask, no `fixed_advice`, no handoff).
fn select_pure_net_action(
    backend: &dyn NeuralBackend,
    oracle: &ScenarioOracle,
    state: &SimState,
) -> Option<Action> {
    let mut eff_mask = legal_action_mask(state, &oracle.ctx, true);
    if !eff_mask.iter().any(|&b| b) {
        eff_mask = legal_action_mask(state, &oracle.ctx, false);
    }
    if !eff_mask.iter().any(|&b| b) {
        return None;
    }

    let evaluator = NeuralEvaluator::new(backend);
    let schema = backend.model_info().schema.as_str();
    if schema == craftzero_nn::policy::POLICY_SCHEMA
        || schema == craftzero_nn::policy::POLICY_SCHEMA_V2
    {
        let out = evaluator.raw_output(oracle, state);
        (0..out.policy_logits.len())
            .filter(|&i| eff_mask[i])
            .max_by(|&i, &j| {
                out.policy_logits[i]
                    .total_cmp(&out.policy_logits[j])
                    .then(j.cmp(&i))
            })
            .map(|idx| ALL_ACTIONS[idx])
    } else {
        let leaf = evaluator.evaluate_batch(oracle, &[*state], &[eff_mask])[0];
        (0..leaf.priors.len())
            .filter(|&i| eff_mask[i])
            .max_by(|&i, &j| leaf.priors[i].total_cmp(&leaf.priors[j]).then(j.cmp(&i)))
            .map(|idx| ALL_ACTIONS[idx])
    }
}

/// Compute a verified deterministic opening certificate reusing the active `oracle.handle_norm`
/// (table mode only; zero extra `BumpPool` allocation, deterministic).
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
    let timeout_ms = if cfg.deterministic {
        0
    } else {
        cfg.async_cert_timeout_ms
    };
    let opts = SolveOptions {
        min_quality: ctx.target_quality.clamp(0, 65535) as u16,
        allow_non_max_quality_override: Some(false),
        max_nodes: cfg.async_cert_max_nodes,
        timeout_ms,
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
            ("MasterMend", true)
        );
        assert_eq!(
            format_output_action(Action::WasteNot2, &legal_spec),
            ("WasteNot2", true)
        );

        // If upstream picks an action not in legal_actions, return honestly without substitution.
        let legal_lv50 = vec!["BasicSynthesis".to_string(), "BasicTouch".to_string()];
        assert_eq!(
            format_output_action(Action::Groundwork, &legal_lv50),
            ("Groundwork", false)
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
    fn v8_tablefree_feature_is_active_for_serve_tuning() {
        let tuning = SearchTuning::for_serve();
        assert!(tuning.table_free);
        assert_eq!(tuning.table_free_handoff_nodes, Some(200_000));
        assert!(tuning.co_root_passthrough);
        assert!(tuning.handoff_reactive_excellent);
        assert_eq!(tuning.horizon_scale, Some(4.0));
        assert_eq!(tuning.horizon_prior_min, Some(0.3));
        assert_eq!(tuning.uncertain_root_threshold, Some(0.75));
        assert_eq!(tuning.interior_prior_temp, Some(1.6));
        assert_eq!(tuning.fpu_reduction, Some(0.05));
        assert_eq!(tuning.gumbel_max_considered, Some(24));
        let hcfg = HandoffConfig::for_serve();
        assert!(hcfg.deterministic);
        assert!(hcfg.reactive_excellent);
    }

    #[test]
    fn lru_oracle_cache_hits_promotes_and_evicts_by_memory_budget() {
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
        assert_eq!(
            rss_guard.len(),
            0,
            "live_rss (2200) + est (600) > 2560 must evict prior slot"
        );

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
        assert_eq!(
            exp_cache.len(),
            0,
            "two high-CP/specialist expert ssh=0 tables must NOT overlap"
        );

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

    #[test]
    fn table_free_opening_disk_cache_roundtrips_some_and_none() {
        assert_eq!(DEFAULT_TABLE_FREE_CACHE_SLOTS, 128);
        let dir = std::env::temp_dir().join(format!(
            "csb-craftzero-cert-cache-test-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        let cache = TableFreeOpeningDiskCache::new(&dir);

        let key = SimContextKey {
            craftsmanship: 5855,
            control: 5424,
            cp: 776,
            level: 100,
            specialist: true,
            delineations: 3,
            recipe_id: Some(38246),
            progress: 11250,
            quality: 31520,
            durability: 60,
            base_progress: 324,
            base_quality: 344,
            job_level: 100,
            is_expert: true,
            conditions_flag: 1523,
            condition_version: "v1/case".to_string(),
            condition_probs_bits: [0u64; craftzero_core::NUM_CONDITIONS],
            force_normal: false,
            decision_delay_us: 0,
            manipulation: true,
            splendorous_buff: false,
            stellar_steady_hand_charges: 0,
            starting_quality: 0,
            target_quality: 31500,
            max_steps: 80,
        };

        assert_eq!(cache.get(&key, 400_000, 0.001), None);

        let route = vec![Action::MuscleMemory, Action::Veneration, Action::Groundwork];
        cache.put(&key, 400_000, 0.001, Some(&route));
        assert_eq!(
            cache.get(&key, 400_000, 0.001),
            Some(Some(route.clone()))
        );
        // Different opening_nodes or step_penalty must miss.
        assert_eq!(cache.get(&key, 600_000, 0.001), None);
        assert_eq!(cache.get(&key, 400_000, 0.002), None);

        // Verified `None` certificate also caches cleanly.
        cache.put(&key, 600_000, 0.001, None);
        assert_eq!(cache.get(&key, 600_000, 0.001), Some(None));

        let _ = std::fs::remove_dir_all(&dir);
    }
}
