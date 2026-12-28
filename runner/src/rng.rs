use std::fs::File;
use std::io::Read;
use std::time::{SystemTime, UNIX_EPOCH};

/// Default fixed environment salt (`"ICEXIVV2"` in ASCII big-endian hex) for reproducible
/// fair comparisons across all solvers. NEVER transmitted over the NDJSON protocol.
pub const DEFAULT_ENV_SALT: u64 = 0x4943_4558_4956_5632;

/// Schema identifier for the SHA-256 domain-separated seed isolation protocol.
pub const SEED_ISOLATION_SCHEME: &str = "sha256_domain_separated_v2";

/// Pure Rust FIPS 180-4 SHA-256 implementation (zero external crate dependencies).
pub fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];

    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut padded = Vec::with_capacity((data.len() + 9).div_ceil(64) * 64);
    padded.extend_from_slice(data);
    padded.push(0x80);
    while padded.len() % 64 != 56 {
        padded.push(0x00);
    }
    padded.extend_from_slice(&bit_len.to_be_bytes());

    let mut w = [0u32; 64];
    for chunk in padded.chunks_exact(64) {
        for (i, word) in chunk.chunks_exact(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }

        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }

        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }

    let mut out = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

/// Generate a fresh cryptographic random environment salt for blind runs (`--random-env-salt`).
pub fn generate_random_env_salt() -> u64 {
    let mut buf = [0u8; 8];
    if let Ok(mut f) = File::open("/dev/urandom")
        && f.read_exact(&mut buf).is_ok()
    {
        return u64::from_le_bytes(buf);
    }
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let pid = std::process::id();
    let mut seed_input = Vec::with_capacity(28);
    seed_input.extend_from_slice(b"fallback-salt:");
    seed_input.extend_from_slice(&nanos.to_le_bytes());
    seed_input.extend_from_slice(&pid.to_le_bytes());
    let digest = sha256(&seed_input);
    u64::from_le_bytes(digest[0..8].try_into().unwrap())
}

/// Deterministic SplitMix64 PRNG aligned with `dataset/recipes_2x_to_7x.json` `seed_protocol`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    pub const GOLDEN_GAMMA: u64 = 0x9E37_79B9_7F4A_7C15;

    #[inline]
    pub const fn new(seed: u64) -> Self {
        Self { state: seed }
    }

    /// Pure SplitMix64 mixing function (matches `splitmix64(x)` in `seed_protocol`).
    #[inline]
    pub const fn mix(mut z: u64) -> u64 {
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    #[inline]
    pub fn next_u64(&mut self) -> u64 {
        self.state = self.state.wrapping_add(Self::GOLDEN_GAMMA);
        Self::mix(self.state)
    }

    /// Uniform float in `[0.0, 1.0)` using the top 53 bits for full IEEE-754 f64 precision.
    #[inline]
    pub fn next_f64(&mut self) -> f64 {
        let bits = self.next_u64() >> 11;
        (bits as f64) * (1.0 / ((1u64 << 53) as f64))
    }

    /// Uniform float in `[0.0, 1.0)` using the top 24 bits for exact IEEE-754 f32 precision
    /// (strictly `< 1.0f32`, avoiding rounding up to `1.0` from `f64 as f32`).
    #[inline]
    pub fn next_f32(&mut self) -> f32 {
        let bits = (self.next_u64() >> 40) as u32;
        (bits as f32) * (1.0 / ((1u32 << 24) as f32))
    }
}

/// FNV-1a 64-bit hash for stable string seeding fallback.
#[inline]
pub fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for &b in bytes {
        hash ^= u64::from(b);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash
}

/// Paired deterministic per-episode RNG streams (separated for condition rolls and action success rolls)
/// so solvers using different probabilistic skills still face identical paired orb streams when prefixes match.
#[derive(Debug, Clone, Copy)]
pub struct EpisodeRng {
    pub episode_seed: u64,
    pub cond_rng: SplitMix64,
    pub action_rng: SplitMix64,
}

impl EpisodeRng {
    pub fn from_seed(episode_seed: u64) -> Self {
        let cond_seed = episode_seed;
        let action_seed = SplitMix64::mix(episode_seed ^ 0x517C_C1B7_2722_0A95);
        Self {
            episode_seed,
            cond_rng: SplitMix64::new(cond_seed),
            action_rng: SplitMix64::new(action_seed),
        }
    }

    /// Derive paired episode seed from dataset `seed_protocol`, `recipe_id` / `case_id`, and episode index `ep`.
    /// Formula from `dataset/recipes_2x_to_7x.json`:
    /// `splitmix64(episode_seeds[ep] ^ (recipe_id * 0x9E3779B97F4A7C15 & 0xFFFFFFFFFFFFFFFF))`
    pub fn derive_seed(
        master_seed: u64,
        episode_seeds: &[u64],
        recipe_id: u32,
        case_id: &str,
        ep: usize,
    ) -> u64 {
        let base_ep_seed = if let Some(&s) = episode_seeds.get(ep) {
            s
        } else {
            let mut rng = SplitMix64::new(master_seed);
            let mut s = 0;
            for _ in 0..=ep {
                s = rng.next_u64();
            }
            s
        };
        let recipe_key = if recipe_id != 0 {
            u64::from(recipe_id).wrapping_mul(SplitMix64::GOLDEN_GAMMA)
        } else {
            fnv1a_64(case_id.as_bytes()).wrapping_mul(SplitMix64::GOLDEN_GAMMA)
        };
        SplitMix64::mix(base_ep_seed ^ recipe_key)
    }

    pub const ENV_SEED_DOMAIN: &'static [u8] = b"bench-runner-env-v2:";
    pub const SOLVER_SEED_DOMAIN: &'static [u8] = b"bench-solver-rng-v2:";

    /// Derive a domain-separated 64-bit seed using one-way SHA-256:
    /// `u64::from_le_bytes(sha256(domain || env_salt_le || dataset_seed_le || recipe_id || ep_idx_le)[0..8])`.
    pub fn derive_domain_seed(
        domain: &[u8],
        env_salt: u64,
        dataset_seed: u64,
        recipe_id: &str,
        ep_idx: usize,
    ) -> u64 {
        let mut buf = Vec::with_capacity(domain.len() + 8 + 8 + recipe_id.len() + 8);
        buf.extend_from_slice(domain);
        buf.extend_from_slice(&env_salt.to_le_bytes());
        buf.extend_from_slice(&dataset_seed.to_le_bytes());
        buf.extend_from_slice(recipe_id.as_bytes());
        buf.extend_from_slice(&(ep_idx as u64).to_le_bytes());
        let digest = sha256(&buf);
        u64::from_le_bytes(digest[0..8].try_into().unwrap())
    }

    /// Derive cryptographically isolated `(env_ep_seed, solver_ep_seed)`:
    /// - `env_ep_seed` drives the runner's authoritative RNG (never sent to solvers).
    /// - `solver_ep_seed` is sent as `episode_start.episode_seed` solely for the solver's own RNG.
    pub fn derive_isolated_seeds(
        env_salt: u64,
        dataset_seed: u64,
        recipe_id: &str,
        ep_idx: usize,
    ) -> (u64, u64) {
        let env_ep_seed = Self::derive_domain_seed(
            Self::ENV_SEED_DOMAIN,
            env_salt,
            dataset_seed,
            recipe_id,
            ep_idx,
        );
        let solver_ep_seed = Self::derive_domain_seed(
            Self::SOLVER_SEED_DOMAIN,
            env_salt,
            dataset_seed,
            recipe_id,
            ep_idx,
        );
        (env_ep_seed, solver_ep_seed)
    }

    #[inline]
    pub fn roll_condition(&mut self) -> f32 {
        self.cond_rng.next_f32()
    }

    /// Returns `true` if an action with `success_rate` (0..=100) succeeds.
    #[inline]
    pub fn roll_success(&mut self, success_rate: u8) -> bool {
        if success_rate >= 100 {
            return true;
        }
        if success_rate == 0 {
            return false;
        }
        self.action_rng.next_f64() * 100.0 < f64::from(success_rate)
    }
}
