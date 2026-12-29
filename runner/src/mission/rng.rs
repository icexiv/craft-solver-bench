use crate::rng::{EpisodeRng, sha256};

/// Domain prefix for runner-private mission RNG streams (never sent to solvers).
pub const MISSION_ENV_SEED_DOMAIN: &[u8] = b"mission-runner-env-v2:";

/// Domain prefix for solver-facing mission RNG seeds (sent via `mission_start` / `episode_start`).
pub const MISSION_SOLVER_SEED_DOMAIN: &[u8] = b"mission-solver-rng-v2:";

/// Domain prefix for isolated normal-HQ outcome rolls (never disturbs orb or action RNG streams).
pub const MISSION_HQ_ROLL_SEED_DOMAIN: &[u8] = b"mission-hq-roll-v2:";

/// Derive a domain-separated 64-bit mission seed using SHA-256:
/// `u64::from_le_bytes(sha256(domain || env_salt_le || dataset_seed_le || mission_id_utf8 || ep_idx_le || craft_attempt_idx_le)[0..8])`.
pub fn derive_mission_domain_seed(
    domain: &[u8],
    env_salt: u64,
    dataset_seed: u64,
    mission_id: &str,
    ep_idx: usize,
    craft_attempt_idx: u64,
) -> u64 {
    let mut buf = Vec::with_capacity(domain.len() + 8 + 8 + mission_id.len() + 8 + 8);
    buf.extend_from_slice(domain);
    buf.extend_from_slice(&env_salt.to_le_bytes());
    buf.extend_from_slice(&dataset_seed.to_le_bytes());
    buf.extend_from_slice(mission_id.as_bytes());
    buf.extend_from_slice(&(ep_idx as u64).to_le_bytes());
    buf.extend_from_slice(&craft_attempt_idx.to_le_bytes());
    let digest = sha256(&buf);
    u64::from_le_bytes(digest[0..8].try_into().unwrap())
}

/// Derive the mission-level base `dataset_seed` for `(mission_unit_id, mission_id, ep_idx)`.
pub fn derive_mission_base_seed(
    master_seed: u64,
    episode_seeds: &[u64],
    mission_unit_id: u32,
    mission_id: &str,
    ep_idx: usize,
) -> u64 {
    EpisodeRng::derive_seed(master_seed, episode_seeds, mission_unit_id, mission_id, ep_idx)
}

/// Derive solver-facing mission-episode seed sent in `mission_start.mission_seed`.
pub fn derive_mission_episode_seed(
    env_salt: u64,
    dataset_seed: u64,
    mission_id: &str,
    ep_idx: usize,
) -> u64 {
    derive_mission_domain_seed(
        MISSION_SOLVER_SEED_DOMAIN,
        env_salt,
        dataset_seed,
        mission_id,
        ep_idx,
        u64::MAX,
    )
}

/// Derive cryptographically isolated `(env_craft_seed, solver_craft_seed)` for a specific
/// craft attempt `(mission_id, ep_idx, craft_attempt_idx)`.
pub fn derive_mission_attempt_seeds(
    env_salt: u64,
    dataset_seed: u64,
    mission_id: &str,
    ep_idx: usize,
    craft_attempt_idx: usize,
) -> (u64, u64) {
    let env_seed = derive_mission_domain_seed(
        MISSION_ENV_SEED_DOMAIN,
        env_salt,
        dataset_seed,
        mission_id,
        ep_idx,
        craft_attempt_idx as u64,
    );
    let solver_seed = derive_mission_domain_seed(
        MISSION_SOLVER_SEED_DOMAIN,
        env_salt,
        dataset_seed,
        mission_id,
        ep_idx,
        craft_attempt_idx as u64,
    );
    (env_seed, solver_seed)
}

/// Derive a dedicated isolated 64-bit seed for normal-HQ item rolls on a specific craft attempt.
pub fn derive_mission_hq_roll_seed(
    env_salt: u64,
    dataset_seed: u64,
    mission_id: &str,
    ep_idx: usize,
    craft_attempt_idx: usize,
) -> u64 {
    derive_mission_domain_seed(
        MISSION_HQ_ROLL_SEED_DOMAIN,
        env_salt,
        dataset_seed,
        mission_id,
        ep_idx,
        craft_attempt_idx as u64,
    )
}
