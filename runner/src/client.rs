use anyhow::{Context, Result, anyhow};
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::Value;
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::os::unix::process::CommandExt;
use std::process::{Child, ChildStdin, Command, Stdio};
#[cfg(target_os = "linux")]
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
#[cfg(target_os = "linux")]
use std::sync::OnceLock;
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use crate::protocol::{
    EpisodeEndReq, EpisodeEndResp, EpisodeStartReq, EpisodeStartResp, HelloReq, HelloResp,
    MissionContext, MissionEndReq, MissionEndResp, MissionEndSummaryPayload, MissionStartReq,
    MissionStartResp, PROTOCOL_VERSION, ProtocolCase, ProtocolMissionSpec, ShutdownReq,
    ShutdownResp, SolveMacroReq, SolveMacroResp, SolverCapabilities, StepReq, StepResp,
};

#[derive(Debug)]
pub enum RpcError {
    Timeout(String),
    ProcessExited(String),
    Protocol(String),
}

impl std::fmt::Display for RpcError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Timeout(s) => write!(f, "timeout: {s}"),
            Self::ProcessExited(s) => write!(f, "process exited: {s}"),
            Self::Protocol(s) => write!(f, "protocol error: {s}"),
        }
    }
}

impl std::error::Error for RpcError {}

pub struct SolverConfig {
    pub cmd: String,
    pub threads: usize,
    pub budget_ms: u64,
    pub max_sims: Option<u64>,
    pub seed: u64,
    pub solver_args: Value,
    pub hello_timeout_ms: u64,
    pub pin_cores: Option<String>,
}

/// Parse a Linux CPU list string such as `"2"`, `"2,3"`, or `"8-11,13"` into sorted unique core IDs.
pub fn parse_core_list(spec: &str) -> Result<Vec<usize>> {
    #[cfg(target_os = "linux")]
    let max_core_id: usize = libc::CPU_SETSIZE as usize;
    #[cfg(not(target_os = "linux"))]
    let max_core_id: usize = 4096;

    const MAX_RANGE_SPAN: usize = 1024;
    let mut cores = Vec::new();
    for part in spec.split(',') {
        let p = part.trim();
        if p.is_empty() {
            continue;
        }
        if let Some((a, b)) = p.split_once('-') {
            let start: usize = a
                .trim()
                .parse()
                .with_context(|| format!("invalid core range start in '{spec}'"))?;
            let end: usize = b
                .trim()
                .parse()
                .with_context(|| format!("invalid core range end in '{spec}'"))?;
            if start > end {
                return Err(anyhow!("invalid reversed core range '{p}' in '{spec}'"));
            }
            if end.saturating_sub(start) > MAX_RANGE_SPAN {
                return Err(anyhow!(
                    "core range '{p}' in '{spec}' exceeds maximum span {MAX_RANGE_SPAN}"
                ));
            }
            if end >= max_core_id {
                return Err(anyhow!(
                    "core id {end} in '{spec}' exceeds platform limit (< {max_core_id})"
                ));
            }
            for c in start..=end {
                cores.push(c);
            }
        } else {
            let c: usize = p
                .parse()
                .with_context(|| format!("invalid core id '{p}' in '{spec}'"))?;
            if c >= max_core_id {
                return Err(anyhow!(
                    "core id {c} in '{spec}' exceeds platform limit (< {max_core_id})"
                ));
            }
            cores.push(c);
        }
    }
    cores.sort_unstable();
    cores.dedup();
    if cores.is_empty() {
        return Err(anyhow!("empty core list '{spec}'"));
    }
    Ok(cores)
}

#[cfg(target_os = "linux")]
#[derive(Clone, Copy)]
struct CpuSetCopy(libc::cpu_set_t);

#[cfg(target_os = "linux")]
unsafe impl Send for CpuSetCopy {}
#[cfg(target_os = "linux")]
unsafe impl Sync for CpuSetCopy {}

#[cfg(target_os = "linux")]
static ORIGINAL_AFFINITY: OnceLock<Option<CpuSetCopy>> = OnceLock::new();
#[cfg(target_os = "linux")]
static RUNNER_PINNED: AtomicBool = AtomicBool::new(false);

/// Read the calling thread's current Linux CPU affinity mask.
#[cfg(target_os = "linux")]
pub fn get_current_affinity() -> Result<libc::cpu_set_t> {
    let mut set: libc::cpu_set_t = unsafe { std::mem::zeroed() };
    let rc = unsafe {
        libc::sched_getaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &mut set)
    };
    if rc != 0 {
        return Err(std::io::Error::last_os_error()).context("sched_getaffinity failed");
    }
    Ok(set)
}

/// Apply an explicit Linux CPU affinity mask to the calling thread.
#[cfg(target_os = "linux")]
pub fn apply_cpu_affinity(cores: &[usize]) -> Result<()> {
    let mut set: libc::cpu_set_t = unsafe { std::mem::zeroed() };
    unsafe {
        libc::CPU_ZERO(&mut set);
        for &c in cores {
            if c < libc::CPU_SETSIZE as usize {
                libc::CPU_SET(c, &mut set);
            }
        }
    }
    let rc = unsafe { libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set) };
    if rc != 0 {
        return Err(std::io::Error::last_os_error())
            .with_context(|| format!("sched_setaffinity failed for cores {cores:?}"));
    }
    Ok(())
}

/// Pin `bench-runner` itself to control-plane cores after snapshotting its original affinity mask.
/// Child solver processes with `--pin-cores` override this mask; children without `--pin-cores`
/// automatically restore the original pre-pin mask in `pre_exec`.
pub fn pin_runner_to_cores(spec: &str) -> Result<Vec<usize>> {
    let _cores = parse_core_list(spec)?;
    #[cfg(not(target_os = "linux"))]
    {
        return Err(anyhow!(
            "--runner-pin-cores is only supported on Linux (got '{spec}')"
        ));
    }
    #[cfg(target_os = "linux")]
    {
        let _ = ORIGINAL_AFFINITY.get_or_init(|| get_current_affinity().ok().map(CpuSetCopy));
        apply_cpu_affinity(&_cores)?;
        RUNNER_PINNED.store(true, Ordering::Release);
        Ok(_cores)
    }
}

#[cfg(target_os = "linux")]
fn saved_original_affinity_if_runner_pinned() -> Option<CpuSetCopy> {
    if !RUNNER_PINNED.load(Ordering::Acquire) {
        return None;
    }
    ORIGINAL_AFFINITY.get().copied().flatten()
}

/// Manages an NDJSON v1 solver adapter child process with strict timeouts and process-group cleanup.
pub struct SolverClient {
    child: Child,
    pid: u32,
    cleaned_up: bool,
    stdin: Option<BufWriter<ChildStdin>>,
    stdout_rx: Receiver<std::io::Result<String>>,
    _stdout_thread: JoinHandle<()>,
    _stderr_thread: JoinHandle<()>,
    stderr_tail: Arc<Mutex<Vec<String>>>,
    pub hello: HelloResp,
}

impl SolverClient {
    pub fn spawn_and_hello(cfg: &SolverConfig) -> Result<Self> {
        let pinned_cores: Option<Vec<usize>> = match cfg.pin_cores.as_deref() {
            Some(s) if !s.trim().is_empty() => Some(parse_core_list(s)?),
            _ => None,
        };
        #[cfg(not(target_os = "linux"))]
        if pinned_cores.is_some() {
            return Err(anyhow!(
                "--pin-cores is only supported on Linux (got {:?})",
                cfg.pin_cores
            ));
        }

        #[cfg(target_os = "linux")]
        let restore_affinity: Option<CpuSetCopy> = if pinned_cores.is_none() {
            saved_original_affinity_if_runner_pinned()
        } else {
            None
        };

        let mut command = Command::new("sh");
        command
            .arg("-c")
            .arg(&cfg.cmd)
            .env("RAYON_NUM_THREADS", cfg.threads.max(1).to_string())
            .env("OMP_NUM_THREADS", "1")
            .env("DOTNET_gcServer", "0")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        // Put child in its own process group so timeouts/shutdown kill the whole subtree cleanly.
        // Pin the child solver process to `pinned_cores` if provided; otherwise, if `bench-runner`
        // itself was pinned via `--runner-pin-cores`, restore the original pre-pin mask so the
        // child solver is not inadvertently restricted to control cores.
        unsafe {
            command.pre_exec(move || {
                if libc::setpgid(0, 0) != 0 {
                    return Err(std::io::Error::last_os_error());
                }
                #[cfg(target_os = "linux")]
                if let Some(ref cores) = pinned_cores {
                    let mut set: libc::cpu_set_t = std::mem::zeroed();
                    libc::CPU_ZERO(&mut set);
                    for &c in cores {
                        if c < libc::CPU_SETSIZE as usize {
                            libc::CPU_SET(c, &mut set);
                        }
                    }
                    if libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set)
                        != 0
                    {
                        return Err(std::io::Error::last_os_error());
                    }
                } else if let Some(orig) = restore_affinity {
                    if libc::sched_setaffinity(
                        0,
                        std::mem::size_of::<libc::cpu_set_t>(),
                        &orig.0,
                    ) != 0
                    {
                        return Err(std::io::Error::last_os_error());
                    }
                }
                Ok(())
            });
        }

        let mut child = command
            .spawn()
            .with_context(|| format!("failed to spawn solver command: {}", cfg.cmd))?;
        let pid = child.id();

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| anyhow!("failed to open child stdin"))?;
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| anyhow!("failed to open child stdout"))?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| anyhow!("failed to open child stderr"))?;

        let (tx, rx) = mpsc::channel::<std::io::Result<String>>();
        let stdout_thread = thread::Builder::new()
            .name("stdout-reader".to_string())
            .spawn(move || {
                let mut reader = BufReader::new(stdout);
                loop {
                    let mut line = String::new();
                    match reader.read_line(&mut line) {
                        Ok(0) => break, // EOF
                        Ok(_) => {
                            if tx.send(Ok(line)).is_err() {
                                break;
                            }
                        }
                        Err(e) => {
                            let _ = tx.send(Err(e));
                            break;
                        }
                    }
                }
            })
            .context("failed to spawn stdout-reader thread")?;

        let stderr_tail: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let stderr_tail_clone = Arc::clone(&stderr_tail);
        let stderr_thread = thread::Builder::new()
            .name("stderr-reader".to_string())
            .spawn(move || {
                let mut reader = BufReader::new(stderr);
                loop {
                    let mut line = String::new();
                    match reader.read_line(&mut line) {
                        Ok(0) | Err(_) => break,
                        Ok(_) => {
                            let trimmed = line.trim_end().to_string();
                            if !trimmed.is_empty()
                                && let Ok(mut buf) = stderr_tail_clone.lock()
                            {
                                if buf.len() >= 32 {
                                    buf.remove(0);
                                }
                                buf.push(trimmed);
                            }
                        }
                    }
                }
            })
            .context("failed to spawn stderr-reader thread")?;

        let mut client = Self {
            child,
            pid,
            cleaned_up: false,
            stdin: Some(BufWriter::new(stdin)),
            stdout_rx: rx,
            _stdout_thread: stdout_thread,
            _stderr_thread: stderr_thread,
            stderr_tail,
            hello: HelloResp {
                ok: false,
                solver_id: String::new(),
                solver_name: String::new(),
                mode: crate::protocol::SolverMode::Step,
                device: "cpu".to_string(),
                supported_actions: Vec::new(),
                version: String::new(),
                capabilities: SolverCapabilities::default(),
                error: None,
            },
        };

        let hello_req = HelloReq {
            op: "hello",
            protocol_version: PROTOCOL_VERSION,
            threads: cfg.threads,
            budget_ms: cfg.budget_ms,
            max_sims: cfg.max_sims,
            seed: cfg.seed,
            solver_args: cfg.solver_args.clone(),
        };

        let resp: HelloResp = client
            .rpc(&hello_req, Duration::from_millis(cfg.hello_timeout_ms))
            .map_err(|e| {
                let tail = client.recent_stderr();
                client.kill_tree();
                anyhow!("hello handshake failed: {e}; stderr tail: {tail}")
            })?;

        if !resp.ok {
            let err_msg = resp
                .error
                .clone()
                .unwrap_or_else(|| "hello returned ok=false".to_string());
            client.kill_tree();
            return Err(anyhow!("solver rejected hello: {err_msg}"));
        }

        client.hello = resp;
        Ok(client)
    }

    pub fn pid(&self) -> u32 {
        self.pid
    }

    pub fn recent_stderr(&self) -> String {
        self.stderr_tail
            .lock()
            .map(|b| b.join(" | "))
            .unwrap_or_default()
    }

    fn send_json<T: Serialize>(&mut self, msg: &T) -> std::result::Result<(), RpcError> {
        let line = serde_json::to_string(msg)
            .map_err(|e| RpcError::Protocol(format!("serialize failed: {e}")))?;
        let stdin = self
            .stdin
            .as_mut()
            .ok_or_else(|| RpcError::ProcessExited("stdin already closed".to_string()))?;
        stdin
            .write_all(line.as_bytes())
            .and_then(|_| stdin.write_all(b"\n"))
            .and_then(|_| stdin.flush())
            .map_err(|e| RpcError::ProcessExited(format!("stdin write failed: {e}")))
    }

    fn recv_json<R: DeserializeOwned>(
        &mut self,
        timeout: Duration,
    ) -> std::result::Result<R, RpcError> {
        match self.stdout_rx.recv_timeout(timeout) {
            Ok(Ok(line)) => {
                let trimmed = line.trim();
                serde_json::from_str::<R>(trimmed).map_err(|e| {
                    RpcError::Protocol(format!("invalid JSON line '{trimmed}': {e}"))
                })
            }
            Ok(Err(io_err)) => Err(RpcError::ProcessExited(format!(
                "stdout read error: {io_err}"
            ))),
            Err(RecvTimeoutError::Timeout) => Err(RpcError::Timeout(format!(
                "exceeded {} ms",
                timeout.as_millis()
            ))),
            Err(RecvTimeoutError::Disconnected) => Err(RpcError::ProcessExited(format!(
                "stdout EOF (stderr: {})",
                self.recent_stderr()
            ))),
        }
    }

    fn rpc<T: Serialize, R: DeserializeOwned>(
        &mut self,
        req: &T,
        timeout: Duration,
    ) -> std::result::Result<R, RpcError> {
        self.send_json(req)?;
        self.recv_json(timeout)
    }

    pub fn solve_macro(
        &mut self,
        req_id: u64,
        case: &ProtocolCase,
        budget_ms: u64,
        timeout_ms: u64,
    ) -> std::result::Result<SolveMacroResp, RpcError> {
        let req = SolveMacroReq {
            op: "solve_macro",
            req_id,
            case,
            budget_ms,
        };
        let resp: SolveMacroResp = self.rpc(&req, Duration::from_millis(timeout_ms))?;
        if resp.req_id != Some(req_id) {
            return Err(RpcError::Protocol(format!(
                "mismatched req_id: expected {req_id}, got {:?}",
                resp.req_id
            )));
        }
        Ok(resp)
    }

    pub fn mission_start(
        &mut self,
        req_id: u64,
        mission_episode_id: &str,
        mission_id: &str,
        mission_unit_id: u32,
        mission_spec: &ProtocolMissionSpec,
        mission_seed: u64,
        timeout_ms: u64,
    ) -> std::result::Result<MissionStartResp, RpcError> {
        let req = MissionStartReq {
            op: "mission_start",
            req_id,
            mission_episode_id,
            mission_id,
            mission_unit_id,
            mission_spec,
            mission_seed,
        };
        let resp: MissionStartResp = self.rpc(&req, Duration::from_millis(timeout_ms))?;
        if resp.req_id != Some(req_id) {
            return Err(RpcError::Protocol(format!(
                "mismatched req_id in mission_start: expected {req_id}, got {:?}",
                resp.req_id
            )));
        }
        Ok(resp)
    }

    pub fn mission_end(
        &mut self,
        req_id: u64,
        mission_episode_id: &str,
        mission_id: &str,
        outcome: &str,
        summary: &MissionEndSummaryPayload,
        timeout_ms: u64,
    ) -> std::result::Result<MissionEndResp, RpcError> {
        let req = MissionEndReq {
            op: "mission_end",
            req_id,
            mission_episode_id,
            mission_id,
            outcome,
            summary,
        };
        let resp: MissionEndResp = self.rpc(&req, Duration::from_millis(timeout_ms))?;
        if resp.req_id != Some(req_id) {
            return Err(RpcError::Protocol(format!(
                "mismatched req_id in mission_end: expected {req_id}, got {:?}",
                resp.req_id
            )));
        }
        if !resp.ok {
            return Err(RpcError::Protocol(format!(
                "mission_end returned ok=false (error={:?})",
                resp.error
            )));
        }
        Ok(resp)
    }

    pub fn episode_start(
        &mut self,
        req_id: u64,
        episode_id: &str,
        case: &ProtocolCase,
        episode_seed: u64,
        timeout_ms: u64,
    ) -> std::result::Result<EpisodeStartResp, RpcError> {
        self.episode_start_with_context(req_id, episode_id, case, episode_seed, None, timeout_ms)
    }

    pub fn episode_start_with_context(
        &mut self,
        req_id: u64,
        episode_id: &str,
        case: &ProtocolCase,
        episode_seed: u64,
        mission_context: Option<&MissionContext>,
        timeout_ms: u64,
    ) -> std::result::Result<EpisodeStartResp, RpcError> {
        let req = EpisodeStartReq {
            op: "episode_start",
            req_id,
            episode_id,
            case,
            episode_seed,
            mission_context,
        };
        let resp: EpisodeStartResp = self.rpc(&req, Duration::from_millis(timeout_ms))?;
        if resp.req_id != Some(req_id) {
            return Err(RpcError::Protocol(format!(
                "mismatched req_id: expected {req_id}, got {:?}",
                resp.req_id
            )));
        }
        Ok(resp)
    }

    pub fn step(
        &mut self,
        req: &StepReq<'_>,
        timeout_ms: u64,
    ) -> std::result::Result<StepResp, RpcError> {
        let resp: StepResp = self.rpc(req, Duration::from_millis(timeout_ms))?;
        if resp.req_id != Some(req.req_id) {
            return Err(RpcError::Protocol(format!(
                "mismatched req_id: expected {}, got {:?}",
                req.req_id, resp.req_id
            )));
        }
        Ok(resp)
    }

    pub fn episode_end(
        &mut self,
        req_id: u64,
        episode_id: &str,
        outcome: &str,
        final_progress: u32,
        final_quality: u32,
        timeout_ms: u64,
    ) -> std::result::Result<EpisodeEndResp, RpcError> {
        let req = EpisodeEndReq {
            op: "episode_end",
            req_id,
            episode_id,
            outcome,
            final_progress,
            final_quality,
        };
        let resp: EpisodeEndResp = self.rpc(&req, Duration::from_millis(timeout_ms))?;
        if resp.req_id != Some(req_id) {
            return Err(RpcError::Protocol(format!(
                "mismatched req_id in episode_end: expected {req_id}, got {:?}",
                resp.req_id
            )));
        }
        if !resp.ok {
            return Err(RpcError::Protocol(format!(
                "episode_end returned ok=false (error={:?})",
                resp.error
            )));
        }
        Ok(resp)
    }

    pub fn shutdown(mut self) {
        let req = ShutdownReq { op: "shutdown" };
        let _ = self.rpc::<_, ShutdownResp>(&req, Duration::from_millis(2000));
        // Close stdin EOF immediately after receiving the shutdown response so adapters
        // blocked on reading the next line exit promptly without waiting for timeout.
        drop(self.stdin.take());
        // Exponential backoff poll (1 -> 2 -> 4 -> 8 -> 16 -> 25 ms) within the same 500 ms total cap.
        let deadline = std::time::Instant::now() + Duration::from_millis(500);
        let mut backoff_ms: u64 = 1;
        loop {
            if let Ok(Some(_)) = self.child.try_wait() {
                break;
            }
            let now = std::time::Instant::now();
            if now >= deadline {
                break;
            }
            let wait = Duration::from_millis(backoff_ms).min(deadline.saturating_duration_since(now));
            thread::sleep(wait);
            backoff_ms = (backoff_ms * 2).min(25);
        }
        // Always sweep the child's process group with SIGKILL so no detached
        // grandchild processes survive even after the lead `sh` process exits.
        self.kill_tree();
    }

    pub fn kill_tree(&mut self) {
        self.cleaned_up = true;
        let pgid = self.pid as libc::pid_t;
        if pgid > 0 {
            unsafe {
                libc::kill(-pgid, libc::SIGKILL);
            }
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Drop for SolverClient {
    fn drop(&mut self) {
        if !self.cleaned_up {
            self.kill_tree();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_core_list_valid_and_rejects_huge_or_out_of_bounds_ids() {
        assert_eq!(parse_core_list("2,4-6,2").unwrap(), vec![2, 4, 5, 6]);
        assert!(parse_core_list("0-10000000").is_err());
        assert!(parse_core_list("99999").is_err());
        assert!(parse_core_list("5-2").is_err());
        assert!(parse_core_list("").is_err());
    }

    #[cfg(target_os = "linux")]
    fn cpus_allowed_list_for_self() -> Vec<usize> {
        let status = std::fs::read_to_string("/proc/thread-self/status").unwrap();
        let line = status
            .lines()
            .find_map(|l| l.strip_prefix("Cpus_allowed_list:"))
            .unwrap()
            .trim();
        parse_core_list(line).unwrap()
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn runner_pin_cores_isolates_parent_and_restores_or_overrides_child() {
        let orig_set = get_current_affinity().unwrap();
        let orig_cores = cpus_allowed_list_for_self();
        if orig_cores.len() < 2 {
            return;
        }
        let runner_core = orig_cores[0];
        let child_core = orig_cores[1];

        struct RestoreGuard(libc::cpu_set_t);
        impl Drop for RestoreGuard {
            fn drop(&mut self) {
                unsafe {
                    let _ = libc::sched_setaffinity(
                        0,
                        std::mem::size_of::<libc::cpu_set_t>(),
                        &self.0,
                    );
                }
                RUNNER_PINNED.store(false, Ordering::Release);
            }
        }
        let _guard = RestoreGuard(orig_set);

        pin_runner_to_cores(&runner_core.to_string()).unwrap();
        assert_eq!(cpus_allowed_list_for_self(), vec![runner_core]);

        // Fake NDJSON adapter that reports its own Cpus_allowed_list in hello.version
        let fake_cmd = r#"read _line; cpus=$(awk '/^Cpus_allowed_list:/{print $2}' /proc/self/status); printf '{"ok":true,"solver_id":"fake","solver_name":"fake","mode":"step","device":"cpu","supported_actions":[],"version":"%s"}\n' "$cpus"; read _line2; printf '{"ok":true}\n'"#;

        // Case 1: explicit --pin-cores overrides runner affinity
        let cfg_pinned = SolverConfig {
            cmd: fake_cmd.to_string(),
            threads: 1,
            budget_ms: 50,
            max_sims: None,
            seed: 42,
            solver_args: Value::Object(Default::default()),
            hello_timeout_ms: 5000,
            pin_cores: Some(child_core.to_string()),
        };
        let client_pinned = SolverClient::spawn_and_hello(&cfg_pinned).unwrap();
        let child_allowed = parse_core_list(&client_pinned.hello.version).unwrap();
        assert_eq!(child_allowed, vec![child_core]);
        client_pinned.shutdown();
        // Parent stays pinned to runner_core
        assert_eq!(cpus_allowed_list_for_self(), vec![runner_core]);

        // Case 2: --pin-cores unset restores original affinity mask instead of inheriting runner_core
        let cfg_unpinned = SolverConfig {
            cmd: fake_cmd.to_string(),
            threads: 1,
            budget_ms: 50,
            max_sims: None,
            seed: 42,
            solver_args: Value::Object(Default::default()),
            hello_timeout_ms: 5000,
            pin_cores: None,
        };
        let client_unpinned = SolverClient::spawn_and_hello(&cfg_unpinned).unwrap();
        let restored_allowed = parse_core_list(&client_unpinned.hello.version).unwrap();
        assert_eq!(restored_allowed, orig_cores);
        client_unpinned.shutdown();
    }

    #[test]
    fn shutdown_closes_stdin_eof_and_exits_fast_with_backoff() {
        // Mock adapter that replies to hello, replies to shutdown, and then blocks reading
        // stdin until EOF before exiting — proving stdin EOF is delivered prior to try_wait
        // and exponential backoff avoids the legacy fixed 25ms minimum sleep.
        let fake_cmd = r#"read _h; printf '{"ok":true,"solver_id":"eof-test","solver_name":"eof-test","mode":"step","device":"cpu","supported_actions":[],"version":"1"}\n'; read _s; printf '{"ok":true}\n'; while read _extra; do :; done"#;
        let cfg = SolverConfig {
            cmd: fake_cmd.to_string(),
            threads: 1,
            budget_ms: 50,
            max_sims: None,
            seed: 42,
            solver_args: Value::Object(Default::default()),
            hello_timeout_ms: 5000,
            pin_cores: None,
        };
        let client = SolverClient::spawn_and_hello(&cfg).unwrap();
        let t0 = std::time::Instant::now();
        client.shutdown();
        let elapsed = t0.elapsed();
        assert!(
            elapsed < Duration::from_millis(200),
            "shutdown should exit promptly upon stdin EOF without hitting the 500ms timeout (took {elapsed:?})"
        );
    }
}
