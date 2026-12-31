pub mod client;
pub mod dataset;
pub mod evaluator;
pub mod mission;
pub mod proc_monitor;
pub mod protocol;
pub mod rng;
pub mod sim;
pub mod worker_loop;

/// Compile-time SHA-256 fingerprint of the simulation core source tree
/// (`src/sim/**`, `src/rng.rs`, `src/mission/{dataset,scoring,rng}.rs`).
/// Used by L3 caches so unrelated runner edits (e.g. proc_monitor, dp, worker_loop)
/// do not invalidate cached simulation results.
pub const SIM_FINGERPRINT: &str = env!("BENCH_SIM_FINGERPRINT");

#[cfg(test)]
mod tests {
    use super::SIM_FINGERPRINT;

    #[test]
    fn sim_fingerprint_is_64_lowercase_hex_chars() {
        assert_eq!(SIM_FINGERPRINT.len(), 64);
        assert!(
            SIM_FINGERPRINT
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        );
    }
}
