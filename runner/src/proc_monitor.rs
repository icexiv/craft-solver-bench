use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet, VecDeque};
use std::fmt::Write as _;
use std::fs;
use std::io::Read;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HardwareInfo {
    pub cpu_model: String,
    pub cpu_logical_cores: usize,
    pub mem_total_mib: f64,
    pub hostname: String,
    pub kernel: String,
}

impl HardwareInfo {
    pub fn collect() -> Self {
        let cpuinfo = fs::read_to_string("/proc/cpuinfo").unwrap_or_default();
        let cpu_model = cpuinfo
            .lines()
            .find_map(|line| {
                let (k, v) = line.split_once(':')?;
                if k.trim() == "model name" {
                    Some(v.trim().to_string())
                } else {
                    None
                }
            })
            .unwrap_or_else(|| "unknown".to_string());

        let cpu_logical_cores = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(1);

        let meminfo = fs::read_to_string("/proc/meminfo").unwrap_or_default();
        let mem_total_kib = meminfo
            .lines()
            .find_map(|line| {
                let rest = line.strip_prefix("MemTotal:")?;
                rest.split_whitespace().next()?.parse::<u64>().ok()
            })
            .unwrap_or(0);

        let hostname = fs::read_to_string("/proc/sys/kernel/hostname")
            .unwrap_or_else(|_| "unknown".to_string())
            .trim()
            .to_string();

        let kernel = fs::read_to_string("/proc/version")
            .unwrap_or_else(|_| "linux".to_string())
            .lines()
            .next()
            .unwrap_or("linux")
            .trim()
            .to_string();

        Self {
            cpu_model,
            cpu_logical_cores,
            mem_total_mib: mem_total_kib as f64 / 1024.0,
            hostname,
            kernel,
        }
    }
}

/// Instantaneous OS snapshot of a process tree rooted at `root_pid`.
#[derive(Debug, Clone, Copy, Default)]
pub struct TreeSnapshot {
    pub alive: bool,
    pub process_count: usize,
    pub total_rss_kib: u64,
    pub total_hwm_kib: u64,
    pub total_threads: u32,
    /// `sum(utime + stime + cutime + cstime)` across all live processes in the subtree.
    /// Monotonically non-decreasing even as short-lived children exit and are reaped into `cutime/cstime`.
    pub total_cpu_ticks: u64,
}

#[derive(Debug, Clone, Copy, Default)]
struct ProcStatEntry {
    ppid: u32,
    utime: u64,
    stime: u64,
    cutime: u64,
    cstime: u64,
}

fn parse_proc_stat(content: &str) -> Option<ProcStatEntry> {
    // Format: `<pid> (<comm>) <state> <ppid> ...`
    // `<comm>` may contain spaces and parentheses; locate the LAST `')'`.
    let rparen = content.rfind(')')?;
    let after = content.get(rparen + 2..)?;
    let mut fields = after.split_whitespace();
    let _state = fields.next()?; // field 3
    let ppid: u32 = fields.next()?.parse().ok()?; // field 4
    // Skip fields 5..=13 (9 fields: pgrp, session, tty_nr, tpgid, flags, minflt, cminflt, majflt, cmajflt)
    for _ in 0..9 {
        fields.next()?;
    }
    let utime: u64 = fields.next()?.parse().ok()?; // field 14
    let stime: u64 = fields.next()?.parse().ok()?; // field 15
    let cutime: u64 = fields.next()?.parse::<i64>().ok()?.max(0) as u64; // field 16
    let cstime: u64 = fields.next()?.parse::<i64>().ok()?.max(0) as u64; // field 17
    Some(ProcStatEntry {
        ppid,
        utime,
        stime,
        cutime,
        cstime,
    })
}

fn parse_proc_status(content: &str) -> (u64, u64, u32) {
    let mut rss_kib = 0u64;
    let mut hwm_kib = 0u64;
    let mut threads = 0u32;
    for line in content.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:")
            && let Some(val) = rest.split_whitespace().next().and_then(|s| s.parse().ok())
        {
            rss_kib = val;
        } else if let Some(rest) = line.strip_prefix("VmHWM:")
            && let Some(val) = rest.split_whitespace().next().and_then(|s| s.parse().ok())
        {
            hwm_kib = val;
        } else if let Some(rest) = line.strip_prefix("Threads:")
            && let Some(val) = rest.split_whitespace().next().and_then(|s| s.parse().ok())
        {
            threads = val;
        }
    }
    (rss_kib, hwm_kib, threads)
}

/// System clock ticks per second (`CLK_TCK`, typically 100 on Linux).
pub fn clock_ticks_per_sec() -> f64 {
    let hz = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if hz > 0 { hz as f64 } else { 100.0 }
}

/// Probe once whether the running kernel exposes `/proc/<pid>/task/<tid>/children`
/// (`CONFIG_PROC_CHILDREN=y`). Older kernels without it fall back to full `/proc` scanning.
fn has_proc_children_support() -> bool {
    static SUPPORTED: OnceLock<bool> = OnceLock::new();
    *SUPPORTED.get_or_init(|| {
        #[cfg(target_os = "linux")]
        {
            let tid = unsafe { libc::syscall(libc::SYS_gettid) };
            if tid > 0 {
                let p = format!("/proc/self/task/{tid}/children");
                return std::path::Path::new(&p).exists();
            }
            false
        }
        #[cfg(not(target_os = "linux"))]
        {
            false
        }
    })
}

fn read_file_into(path: &str, buf: &mut String) -> std::io::Result<()> {
    let mut f = fs::File::open(path)?;
    buf.clear();
    f.read_to_string(buf)?;
    Ok(())
}

fn push_children_from_file(
    path: &str,
    buf: &mut String,
    visited: &mut Vec<u32>,
    queue: &mut VecDeque<u32>,
) -> std::io::Result<()> {
    read_file_into(path, buf)?;
    for tok in buf.split_whitespace() {
        if let Ok(cid) = tok.parse::<u32>()
            && !visited.contains(&cid)
        {
            visited.push(cid);
            queue.push_back(cid);
        }
    }
    Ok(())
}

/// Fast O(subtree_size) process-tree snapshot via `/proc/<pid>/task/*/children`.
pub fn sample_process_tree_fast(root_pid: u32) -> TreeSnapshot {
    let mut visited: Vec<u32> = Vec::with_capacity(8);
    let mut queue: VecDeque<u32> = VecDeque::with_capacity(8);
    let mut path_buf = String::with_capacity(64);
    let mut content_buf = String::with_capacity(2048);

    visited.push(root_pid);
    queue.push_back(root_pid);

    let mut snap = TreeSnapshot::default();

    while let Some(pid) = queue.pop_front() {
        path_buf.clear();
        let _ = write!(&mut path_buf, "/proc/{pid}/stat");
        if read_file_into(&path_buf, &mut content_buf).is_err() {
            if pid == root_pid {
                return TreeSnapshot::default();
            }
            continue;
        }
        let Some(st) = parse_proc_stat(&content_buf) else {
            if pid == root_pid {
                return TreeSnapshot::default();
            }
            continue;
        };

        snap.alive = true;
        snap.process_count += 1;
        snap.total_cpu_ticks = snap
            .total_cpu_ticks
            .saturating_add(st.utime)
            .saturating_add(st.stime)
            .saturating_add(st.cutime)
            .saturating_add(st.cstime);

        let mut threads: u32 = 1;
        path_buf.clear();
        let _ = write!(&mut path_buf, "/proc/{pid}/status");
        if read_file_into(&path_buf, &mut content_buf).is_ok() {
            let (rss, hwm, t) = parse_proc_status(&content_buf);
            snap.total_rss_kib = snap.total_rss_kib.saturating_add(rss);
            snap.total_hwm_kib = snap.total_hwm_kib.saturating_add(hwm);
            snap.total_threads = snap.total_threads.saturating_add(t);
            threads = t;
        }

        // Fast path for single-threaded processes: avoid `read_dir("/proc/{pid}/task")`.
        let mut children_read = false;
        if threads <= 1 {
            path_buf.clear();
            let _ = write!(&mut path_buf, "/proc/{pid}/task/{pid}/children");
            if push_children_from_file(&path_buf, &mut content_buf, &mut visited, &mut queue).is_ok()
            {
                children_read = true;
            }
        }
        if !children_read {
            path_buf.clear();
            let _ = write!(&mut path_buf, "/proc/{pid}/task");
            if let Ok(entries) = fs::read_dir(&path_buf) {
                let mut child_path = String::with_capacity(64);
                for entry in entries.flatten() {
                    let tid_os = entry.file_name();
                    let Some(tid_str) = tid_os.to_str() else {
                        continue;
                    };
                    child_path.clear();
                    let _ = write!(&mut child_path, "/proc/{pid}/task/{tid_str}/children");
                    let _ = push_children_from_file(
                        &child_path,
                        &mut content_buf,
                        &mut visited,
                        &mut queue,
                    );
                }
            }
        }
    }

    snap
}

/// Fallback full `/proc` scan used only on kernels without `CONFIG_PROC_CHILDREN`.
pub fn sample_process_tree_full_scan(root_pid: u32) -> TreeSnapshot {
    let Ok(entries) = fs::read_dir("/proc") else {
        return TreeSnapshot::default();
    };

    let mut stats: HashMap<u32, ProcStatEntry> = HashMap::new();
    let mut children_map: HashMap<u32, Vec<u32>> = HashMap::new();

    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name_str) = name.to_str() else {
            continue;
        };
        if !name_str.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let Ok(pid) = name_str.parse::<u32>() else {
            continue;
        };
        let stat_path = format!("/proc/{pid}/stat");
        if let Ok(content) = fs::read_to_string(stat_path)
            && let Some(parsed) = parse_proc_stat(&content)
        {
            children_map.entry(parsed.ppid).or_default().push(pid);
            stats.insert(pid, parsed);
        }
    }

    if !stats.contains_key(&root_pid) {
        return TreeSnapshot::default();
    }

    let mut visited: HashSet<u32> = HashSet::new();
    let mut queue: VecDeque<u32> = VecDeque::new();
    visited.insert(root_pid);
    queue.push_back(root_pid);

    let mut snap = TreeSnapshot {
        alive: true,
        ..TreeSnapshot::default()
    };

    while let Some(pid) = queue.pop_front() {
        snap.process_count += 1;
        if let Some(st) = stats.get(&pid) {
            snap.total_cpu_ticks = snap
                .total_cpu_ticks
                .saturating_add(st.utime)
                .saturating_add(st.stime)
                .saturating_add(st.cutime)
                .saturating_add(st.cstime);
        }
        let status_path = format!("/proc/{pid}/status");
        if let Ok(content) = fs::read_to_string(status_path) {
            let (rss, hwm, threads) = parse_proc_status(&content);
            snap.total_rss_kib = snap.total_rss_kib.saturating_add(rss);
            snap.total_hwm_kib = snap.total_hwm_kib.saturating_add(hwm);
            snap.total_threads = snap.total_threads.saturating_add(threads);
        }
        if let Some(kids) = children_map.get(&pid) {
            for &kid in kids {
                if visited.insert(kid) {
                    queue.push_back(kid);
                }
            }
        }
    }

    snap
}

/// Collect all live PIDs in the process tree rooted at `root_pid` via `/proc/<pid>/task/*/children`.
pub fn collect_process_tree_pids(root_pid: u32) -> Vec<u32> {
    if !has_proc_children_support() {
        return vec![root_pid];
    }
    let mut visited: Vec<u32> = Vec::with_capacity(8);
    let mut queue: VecDeque<u32> = VecDeque::with_capacity(8);
    let mut path_buf = String::with_capacity(64);
    let mut content_buf = String::with_capacity(2048);

    visited.push(root_pid);
    queue.push_back(root_pid);

    while let Some(pid) = queue.pop_front() {
        let mut threads: u32 = 1;
        path_buf.clear();
        let _ = write!(&mut path_buf, "/proc/{pid}/status");
        if read_file_into(&path_buf, &mut content_buf).is_ok() {
            let (_, _, t) = parse_proc_status(&content_buf);
            threads = t;
        }
        let mut children_read = false;
        if threads <= 1 {
            path_buf.clear();
            let _ = write!(&mut path_buf, "/proc/{pid}/task/{pid}/children");
            if push_children_from_file(&path_buf, &mut content_buf, &mut visited, &mut queue).is_ok()
            {
                children_read = true;
            }
        }
        if !children_read {
            path_buf.clear();
            let _ = write!(&mut path_buf, "/proc/{pid}/task");
            if let Ok(entries) = fs::read_dir(&path_buf) {
                let mut child_path = String::with_capacity(64);
                for entry in entries.flatten() {
                    let tid_os = entry.file_name();
                    let Some(tid_str) = tid_os.to_str() else {
                        continue;
                    };
                    child_path.clear();
                    let _ = write!(&mut child_path, "/proc/{pid}/task/{tid_str}/children");
                    let _ = push_children_from_file(
                        &child_path,
                        &mut content_buf,
                        &mut visited,
                        &mut queue,
                    );
                }
            }
        }
    }
    visited
}

/// Reset kernel `VmHWM` (`hiwater_rss`) to current `VmRSS` for every process in the subtree
/// rooted at `root_pid` by writing `"5\n"` to `/proc/<pid>/clear_refs` (Linux 4.0+).
/// Returns the number of processes successfully reset.
pub fn reset_process_tree_hwm(root_pid: u32) -> usize {
    #[cfg(not(target_os = "linux"))]
    {
        let _ = root_pid;
        0
    }
    #[cfg(target_os = "linux")]
    {
        let pids = collect_process_tree_pids(root_pid);
        let mut cleared = 0usize;
        for pid in pids {
            let path = format!("/proc/{pid}/clear_refs");
            if fs::write(&path, b"5\n").is_ok() {
                cleared += 1;
            }
        }
        cleared
    }
}

/// Snapshot the entire live process tree rooted at `root_pid` by reading `/proc`.
/// Uses O(subtree_size) traversal via `/proc/<pid>/task/*/children` when supported by the kernel.
pub fn sample_process_tree(root_pid: u32) -> TreeSnapshot {
    if has_proc_children_support() {
        sample_process_tree_fast(root_pid)
    } else {
        sample_process_tree_full_scan(root_pid)
    }
}

/// Resource metrics aggregated over one recipe evaluation window.
#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize)]
pub struct WindowResourceStats {
    pub wall_ms: f64,
    pub peak_rss_mib: f64,
    pub global_hwm_mib: f64,
    pub cpu_core_ms: f64,
    pub cpu_pct: f64,
    pub max_threads: u32,
    pub samples: usize,
}

#[derive(Debug, Clone, Copy, Default)]
struct SamplerAccum {
    peak_rss_kib: u64,
    peak_hwm_kib: u64,
    max_threads: u32,
    retired_cpu_ticks: u64,
    current_start_cpu_ticks: u64,
    current_max_cpu_ticks: u64,
    current_last_cpu_ticks: u64,
    current_retired: bool,
    samples: usize,
}

impl SamplerAccum {
    fn record(&mut self, snap: TreeSnapshot) {
        if !snap.alive {
            return;
        }
        self.samples += 1;
        self.peak_rss_kib = self.peak_rss_kib.max(snap.total_rss_kib);
        self.peak_hwm_kib = self.peak_hwm_kib.max(snap.total_hwm_kib);
        self.max_threads = self.max_threads.max(snap.total_threads);
        self.current_max_cpu_ticks = self.current_max_cpu_ticks.max(snap.total_cpu_ticks);
        self.current_last_cpu_ticks = snap.total_cpu_ticks;
    }

    fn retire_current(&mut self) {
        if self.current_retired {
            return;
        }
        let end_ticks = self.current_max_cpu_ticks.max(self.current_last_cpu_ticks);
        let delta = end_ticks.saturating_sub(self.current_start_cpu_ticks);
        self.retired_cpu_ticks = self.retired_cpu_ticks.saturating_add(delta);
        self.current_start_cpu_ticks = 0;
        self.current_max_cpu_ticks = 0;
        self.current_last_cpu_ticks = 0;
        self.current_retired = true;
    }

    fn total_delta_ticks(&self) -> u64 {
        if self.current_retired {
            self.retired_cpu_ticks
        } else {
            let end_ticks = self.current_max_cpu_ticks.max(self.current_last_cpu_ticks);
            self.retired_cpu_ticks
                .saturating_add(end_ticks.saturating_sub(self.current_start_cpu_ticks))
        }
    }
}

struct SharedMonitorState {
    stop: bool,
    accum: SamplerAccum,
}

/// Background `/proc` tree monitor scoped to a single recipe evaluation window.
/// Supports dynamic PID updates on mid-recipe respawn (preserving prior process CPU ticks)
/// and instant wakeup via `Condvar` so `wall_ms` is never inflated by polling sleep intervals.
pub struct ProcWindowMonitor {
    root_pid: Arc<AtomicU32>,
    use_hwm_for_peak_rss: bool,
    start_instant: Instant,
    shared: Arc<(Mutex<SharedMonitorState>, Condvar)>,
    handle: Option<JoinHandle<()>>,
}

impl ProcWindowMonitor {
    /// Start monitoring `root_pid` at `interval_ms` (default 50ms), anchored at `Instant::now()`.
    /// When `isolated_process` is `true`, `peak_rss_mib` includes kernel `VmHWM` to capture sub-interval spikes.
    /// When `isolated_process` is `false` (persistent solver), `peak_rss_mib` uses windowed `VmRSS` so
    /// earlier recipes' `VmHWM` does not mask later recipes.
    pub fn start(root_pid: u32, interval_ms: u64, isolated_process: bool) -> Self {
        Self::start_at(root_pid, interval_ms, isolated_process, Instant::now())
    }

    /// Start monitoring a reused persistent worker after atomically resetting `VmHWM` via
    /// `/proc/<pid>/clear_refs = 5`. Tracks delta CPU ticks from current baseline while using
    /// freshly-reset kernel `VmHWM` to capture transient spikes without cross-task pollution.
    pub fn start_reused_with_hwm_reset(root_pid: u32, interval_ms: u64) -> Self {
        let cleared = if root_pid != 0 {
            reset_process_tree_hwm(root_pid)
        } else {
            0
        };
        Self::start_inner(root_pid, interval_ms, false, cleared > 0, Instant::now())
    }

    /// Start monitoring `root_pid` with an explicit window start instant (`window_start`).
    /// For `isolated_process == true`, pass the instant captured right before process spawn so
    /// `cpu_core_ms` (from tick 0) and `wall_ms` (from `window_start`) cover the exact same window.
    pub fn start_at(
        root_pid: u32,
        interval_ms: u64,
        isolated_process: bool,
        window_start: Instant,
    ) -> Self {
        Self::start_inner(
            root_pid,
            interval_ms,
            isolated_process,
            isolated_process,
            window_start,
        )
    }

    fn start_inner(
        root_pid: u32,
        interval_ms: u64,
        cpu_from_zero: bool,
        use_hwm_for_peak_rss: bool,
        window_start: Instant,
    ) -> Self {
        let initial = sample_process_tree(root_pid);
        let start_cpu_ticks = if cpu_from_zero {
            0
        } else {
            initial.total_cpu_ticks
        };
        let mut init_accum = SamplerAccum {
            current_start_cpu_ticks: start_cpu_ticks,
            ..SamplerAccum::default()
        };
        init_accum.record(initial);

        let root_pid_atomic = Arc::new(AtomicU32::new(root_pid));
        let root_pid_clone = Arc::clone(&root_pid_atomic);
        let shared = Arc::new((
            Mutex::new(SharedMonitorState {
                stop: false,
                accum: init_accum,
            }),
            Condvar::new(),
        ));
        let shared_clone = Arc::clone(&shared);
        let interval = Duration::from_millis(interval_ms.max(1));

        let handle = thread::Builder::new()
            .name("proc-monitor".to_string())
            .spawn(move || {
            let (lock, cvar) = &*shared_clone;
            loop {
                {
                    let guard = lock.lock().unwrap_or_else(|e| e.into_inner());
                    if guard.stop {
                        break;
                    }
                    let (guard, _) = cvar
                        .wait_timeout(guard, interval)
                        .unwrap_or_else(|e| e.into_inner());
                    if guard.stop {
                        break;
                    }
                }
                let pid = root_pid_clone.load(Ordering::Acquire);
                if pid == 0 {
                    continue;
                }
                let snap = sample_process_tree(pid);
                let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
                if !guard.stop
                    && !guard.accum.current_retired
                    && root_pid_clone.load(Ordering::Acquire) == pid
                {
                    guard.accum.record(snap);
                }
            }
        })
        .expect("failed to spawn proc-monitor thread");

        Self {
            root_pid: root_pid_atomic,
            use_hwm_for_peak_rss,
            start_instant: window_start,
            shared,
            handle: Some(handle),
        }
    }

    /// Snapshot and bank the current process's accumulated CPU ticks before killing it on respawn.
    pub fn retire_current_process(&self) {
        let pid = self.root_pid.load(Ordering::Acquire);
        let snap = if pid != 0 {
            sample_process_tree(pid)
        } else {
            TreeSnapshot::default()
        };
        let (lock, _) = &*self.shared;
        let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
        if !guard.accum.current_retired && self.root_pid.load(Ordering::Acquire) == pid {
            guard.accum.record(snap);
        }
        guard.accum.retire_current();
        self.root_pid.store(0, Ordering::Release);
    }

    /// Update the monitored root PID after a mid-recipe process respawn, preserving CPU ticks
    /// already consumed by previous process(es) in this recipe window.
    pub fn set_root_pid(&self, new_pid: u32) {
        let prev_pid = self.root_pid.load(Ordering::Acquire);
        let prev_snap = if prev_pid != 0 && prev_pid != new_pid {
            sample_process_tree(prev_pid)
        } else {
            TreeSnapshot::default()
        };
        let new_snap = if new_pid != 0 {
            sample_process_tree(new_pid)
        } else {
            TreeSnapshot::default()
        };
        let (lock, _) = &*self.shared;
        let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
        if prev_pid != 0 && prev_pid != new_pid && !guard.accum.current_retired {
            guard.accum.record(prev_snap);
            guard.accum.retire_current();
        }
        self.root_pid.store(new_pid, Ordering::Release);
        guard.accum.current_start_cpu_ticks = 0;
        guard.accum.current_max_cpu_ticks = 0;
        guard.accum.current_last_cpu_ticks = 0;
        guard.accum.current_retired = false;
        guard.accum.record(new_snap);
    }

    /// Stop monitoring and return the window's final resource measurements.
    pub fn finish(mut self) -> WindowResourceStats {
        // Capture wall_ms BEFORE signaling stop or joining the polling thread so polling
        // teardown latency never inflates wall_ms.
        let wall_ms = self.start_instant.elapsed().as_secs_f64() * 1000.0;
        let pid = self.root_pid.load(Ordering::Acquire);
        let final_snap = if pid != 0 {
            sample_process_tree(pid)
        } else {
            TreeSnapshot::default()
        };

        let (lock, cvar) = &*self.shared;
        {
            let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            if !guard.accum.current_retired && pid != 0 {
                guard.accum.record(final_snap);
            }
            guard.stop = true;
            cvar.notify_all();
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }

        let accum = lock.lock().unwrap_or_else(|e| e.into_inner()).accum;
        let delta_ticks = accum.total_delta_ticks();
        let clk_tck = clock_ticks_per_sec();
        let cpu_core_ms = (delta_ticks as f64) * 1000.0 / clk_tck;
        let cpu_pct = if wall_ms > 0.001 {
            (cpu_core_ms / wall_ms) * 100.0
        } else {
            0.0
        };

        let effective_rss_kib = if self.use_hwm_for_peak_rss {
            accum.peak_rss_kib.max(accum.peak_hwm_kib)
        } else {
            accum.peak_rss_kib
        };
        let global_hwm_kib = accum.peak_rss_kib.max(accum.peak_hwm_kib);

        WindowResourceStats {
            wall_ms,
            peak_rss_mib: effective_rss_kib as f64 / 1024.0,
            global_hwm_mib: global_hwm_kib as f64 / 1024.0,
            cpu_core_ms,
            cpu_pct,
            max_threads: accum.max_threads,
            samples: accum.samples,
        }
    }
}

impl Drop for ProcWindowMonitor {
    fn drop(&mut self) {
        let (lock, cvar) = &*self.shared;
        {
            let mut guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            guard.stop = true;
            cvar.notify_all();
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Command;

    #[test]
    fn sample_process_tree_fast_matches_full_scan_single_process() {
        let mut child = Command::new("sleep")
            .arg("5")
            .spawn()
            .expect("spawn single sleep process");
        let pid = child.id();
        let fast = sample_process_tree_fast(pid);
        let full = sample_process_tree_full_scan(pid);
        let _ = child.kill();
        let _ = child.wait();

        assert!(fast.alive);
        assert!(full.alive);
        assert_eq!(fast.process_count, 1);
        assert_eq!(fast.process_count, full.process_count);
        assert!(fast.total_rss_kib > 0);
        assert!(fast.total_hwm_kib >= fast.total_rss_kib);
        assert_eq!(fast.total_threads, full.total_threads);
        assert!(full.total_cpu_ticks >= fast.total_cpu_ticks);
    }

    #[test]
    fn sample_process_tree_fast_matches_full_scan_with_children() {
        if !has_proc_children_support() {
            return;
        }
        let mut child = Command::new("sh")
            .arg("-c")
            .arg("sleep 5 & sleep 5 & wait")
            .spawn()
            .expect("spawn shell with children");
        let root_pid = child.id();

        // Wait briefly for both background sleeps to spawn
        let mut fast = TreeSnapshot::default();
        let mut full = TreeSnapshot::default();
        for _ in 0..40 {
            fast = sample_process_tree_fast(root_pid);
            if fast.process_count >= 3 {
                full = sample_process_tree_full_scan(root_pid);
                if full.process_count == fast.process_count {
                    break;
                }
            }
            thread::sleep(Duration::from_millis(25));
        }

        // Clean up process subtree
        let _ = Command::new("pkill")
            .arg("-P")
            .arg(root_pid.to_string())
            .status();
        let _ = child.kill();
        let _ = child.wait();

        assert!(fast.alive && full.alive);
        assert!(
            fast.process_count >= 3,
            "expected >= 3 processes in subtree, got {}",
            fast.process_count
        );
        assert_eq!(fast.process_count, full.process_count);
        assert!(fast.total_rss_kib > 0 && full.total_rss_kib > 0);
        assert!(fast.total_hwm_kib > 0 && full.total_hwm_kib > 0);
        assert_eq!(fast.total_threads, full.total_threads);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn reset_process_tree_hwm_clears_peak_on_linux() {
        use std::io::{BufRead, BufReader, Write};
        use std::process::Stdio;
        let py_script = r#"
import mmap, sys
m = mmap.mmap(-1, 24 * 1024 * 1024)
for i in range(0, 24 * 1024 * 1024, 4096):
    m[i] = 1
m.close()
print("READY", flush=True)
sys.stdin.readline()
"#;
        let mut child = Command::new("python3")
            .arg("-c")
            .arg(py_script)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("spawn python3 child");
        let pid = child.id();
        let mut reader = BufReader::new(child.stdout.take().unwrap());
        let mut line = String::new();
        reader.read_line(&mut line).expect("read READY");
        assert_eq!(line.trim(), "READY");

        let before = sample_process_tree_fast(pid);
        assert!(
            before.total_hwm_kib > before.total_rss_kib + 12 * 1024,
            "expected VmHWM ({}) >> VmRSS ({}) after 24MiB mmap unmap",
            before.total_hwm_kib,
            before.total_rss_kib
        );

        let cleared = reset_process_tree_hwm(pid);
        assert!(cleared >= 1, "expected clear_refs=5 to reset >=1 pid");
        let after = sample_process_tree_fast(pid);
        assert!(
            after.total_hwm_kib + 12 * 1024 < before.total_hwm_kib,
            "expected VmHWM after reset ({}) << before ({})",
            after.total_hwm_kib,
            before.total_hwm_kib
        );

        if let Some(mut stdin) = child.stdin.take() {
            let _ = writeln!(stdin, "exit");
        }
        let _ = child.wait();
    }
}
