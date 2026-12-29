use bench_runner::dataset::{CaseResolutionOptions, DatasetFile};
use bench_runner::evaluator::{RunConfig, run_benchmark};
use bench_runner::mission::{
    EffectiveMissionPolicy, MISSION_ENV_SEED_DOMAIN, MISSION_SOLVER_SEED_DOMAIN,
    MissionDatasetFile, MissionDutyActionKind, MissionOutcome, MissionPolicy,
    MissionResolutionOptions, MissionRunConfig, MissionType, RecipeRole, TimingModelKind,
    allocate_craft_charges, derive_mission_attempt_seeds, derive_mission_episode_seed,
    run_mission_benchmark,
};
use bench_runner::protocol::SolverCapabilities;
use bench_runner::rng::{DEFAULT_ENV_SALT, EpisodeRng};
use bench_runner::sim::{OrbModelOverride, SimEngine, SimState};
use serde_json::{Value, json};
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

static TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

fn single_dataset_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../dataset/recipes_2x_to_7x.json")
}

fn mission_dataset_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../dataset/cosmic_missions_7x.json")
}

fn unique_temp_path(prefix: &str, ext: &str) -> PathBuf {
    let seq = TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!(
        "bench_runner_mission_{prefix}_{}_{seq}.{ext}",
        std::process::id()
    ))
}

fn py_cmd(script: &str) -> String {
    format!("python3 -u -c '{}'", script.replace('\'', "'\"'\"'"))
}

fn base_mission_cfg(solver_cmd: String, solver_id: &str) -> MissionRunConfig {
    MissionRunConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "era_bis".to_string(),
        timing_model: TimingModelKind::StandardLive,
        mission_policy: MissionPolicy::Auto,
        solver_cmd,
        solver_id: solver_id.to_string(),
        solver_label: solver_id.to_string(),
        episodes_mission: 2,
        budget_ms: 50,
        macro_budget_ms: 2000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 500,
        macro_timeout_grace_ms: 1000,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_mission: false,
        only_missions: None,
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
    }
}

#[test]
fn test_single_craft_duty_charge_cap_resolution_and_report_meta() {
    let ds = DatasetFile::load(&single_dataset_path()).expect("single dataset load failed");
    let ssh4 = ds
        .recipes
        .iter()
        .enumerate()
        .find(|(_, r)| r.id == "dt_7_51_cosmic_auxesia_master_ii_ssh4")
        .unwrap();
    let mm4 = ds
        .recipes
        .iter()
        .enumerate()
        .find(|(_, r)| r.id == "dt_7_51_cosmic_auxesia_master_iii_mm4")
        .unwrap();
    let ssh2 = ds
        .recipes
        .iter()
        .enumerate()
        .find(|(_, r)| r.id == "dt_7_51_cosmic_auxesia_normal_ssh2")
        .unwrap();

    for (cap, exp_ssh4, exp_mm4, exp_ssh2) in [
        (None, 4u8, 4u8, 2u8),
        (Some(1), 1, 1, 1),
        (Some(0), 0, 0, 0),
        (Some(3), 3, 3, 2),
    ] {
        let opts = CaseResolutionOptions {
            profile: "era_bis".to_string(),
            max_steps: 250,
            force_specialist: false,
            condition_model_override: None,
            orb_model_override: OrbModelOverride::Dataset,
            duty_charge_cap: cap,
        };
        let r_ssh4 = ds.resolve_recipe(ssh4.0, ssh4.1, &opts).unwrap();
        let r_mm4 = ds.resolve_recipe(mm4.0, mm4.1, &opts).unwrap();
        let r_ssh2 = ds.resolve_recipe(ssh2.0, ssh2.1, &opts).unwrap();
        assert_eq!(r_ssh4.recipe_spec.stellar_steady_hand_charges, exp_ssh4);
        assert_eq!(r_ssh4.protocol_case.recipe.stellar_steady_hand_charges, exp_ssh4);
        assert_eq!(r_mm4.recipe_spec.material_miracle_charges, exp_mm4);
        assert_eq!(r_mm4.protocol_case.recipe.material_miracle_charges, exp_mm4);
        assert_eq!(r_ssh2.recipe_spec.stellar_steady_hand_charges, exp_ssh2);
    }

    // End-to-end check that BenchmarkReport.meta records duty_charge_cap and adapter observes truncated charges
    let capture_path = unique_temp_path("duty_cap", "json");
    let py = format!(
        r#"
import json, sys
seen = {{}}
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "cap-check", "solver_name": "Cap Check",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }}), flush=True)
    elif op == "episode_start":
        rec = msg["case"]["recipe"]
        seen[msg["case"]["id"]] = (rec["stellar_steady_hand_charges"], rec["material_miracle_charges"])
        with open({capture:?}, "w") as f:
            json.dump(seen, f)
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "step":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}}), flush=True)
    elif op == "episode_end":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"#,
        capture = capture_path.to_string_lossy()
    );

    let cfg = RunConfig {
        dataset_path: single_dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(&py),
        solver_id: "cap-check".to_string(),
        solver_label: "Cap Check".to_string(),
        episodes_normal: 1,
        episodes_expert: 1,
        budget_ms: 50,
        macro_budget_ms: 2000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 500,
        macro_timeout_grace_ms: 1000,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_recipe: false,
        only_recipes: Some(vec![
            "dt_7_51_cosmic_auxesia_master_ii_ssh4".to_string(),
            "dt_7_51_cosmic_auxesia_master_iii_mm4".to_string(),
        ]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: Some(1),
    };

    let rep = run_benchmark(&cfg).expect("duty_charge_cap benchmark failed");
    assert_eq!(rep.meta.duty_charge_cap, Some(1));
    let seen: Value = serde_json::from_str(&fs::read_to_string(&capture_path).unwrap()).unwrap();
    assert_eq!(seen["dt_7_51_cosmic_auxesia_master_ii_ssh4"], json!([1, 0]));
    assert_eq!(seen["dt_7_51_cosmic_auxesia_master_iii_mm4"], json!([0, 1]));
    let _ = fs::remove_file(&capture_path);
}

#[test]
fn test_load_real_cosmic_missions_all_profiles_timings_and_orb_overrides() {
    let ds = MissionDatasetFile::load(&mission_dataset_path()).expect("mission dataset load failed");
    assert_eq!(ds.missions.len(), 10);
    assert_eq!(ds.mission_count, 10);

    for profile in ["era_bis", "current_lv100_175tool", "budget_no_potion"] {
        for timing_model in [TimingModelKind::StandardLive, TimingModelKind::IdealGcd] {
            let opts = MissionResolutionOptions {
                profile: profile.to_string(),
                max_steps: 250,
                force_specialist: false,
                condition_model_override: None,
                orb_model_override: OrbModelOverride::Dataset,
                timing_model,
            };
            for m in &ds.missions {
                let res = ds.resolve_mission(m, &opts).unwrap_or_else(|e| {
                    panic!("failed to resolve {} under {}: {}", m.id, profile, e)
                });
                assert_eq!(res.splendorous_good_bonus, profile == "current_lv100_175tool");
                for r in &res.recipes {
                    assert_eq!(
                        r.crafter_spec.splendorous_good_bonus,
                        profile == "current_lv100_175tool"
                    );
                    let s0 = SimState::initial(&r.recipe_spec, &r.crafter_spec);
                    let legal = SimEngine::legal_actions(&s0, &r.recipe_spec, &r.crafter_spec);
                    assert!(!legal.is_empty());
                }
            }
        }
    }

    // Verify community orb override leaves U1395 (38198, flag=1523 community row 7) intact
    // while switching U1392 (37984, non-expert 86/12/2%) to community QA (71/25/4%)
    let opts_cm = MissionResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Community,
        timing_model: TimingModelKind::StandardLive,
    };
    let u1395 = ds.missions.iter().find(|m| m.mission_id == 1395).unwrap();
    let res_u1395 = ds.resolve_mission(u1395, &opts_cm).unwrap();
    let p_u1395 = res_u1395.recipes[0].recipe_spec.condition_model.to_protocol_probs();
    assert!((p_u1395["Normal"] - 0.51).abs() < 1e-4, "U1395 row7 Normal must stay 0.51, got {:?}", p_u1395);
    assert!((p_u1395["Sturdy"] - 0.03).abs() < 1e-4);

    let u1392 = ds.missions.iter().find(|m| m.mission_id == 1392).unwrap();
    let res_u1392 = ds.resolve_mission(u1392, &opts_cm).unwrap();
    let p_u1392 = res_u1392.recipes[0].recipe_spec.condition_model.to_protocol_probs();
    assert!((p_u1392["Normal"] - 0.71).abs() < 1e-4);
    assert!((p_u1392["Good"] - 0.25).abs() < 1e-4);
}

#[test]
fn test_mission_rng_deterministic_domain_isolation() {
    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    let m_id = "dt_7_41_oizys_u1067_chain_ssh1_zero_retry";
    let base_seed = EpisodeRng::derive_seed(
        ds.seed_protocol.master_seed,
        &ds.seed_protocol.episode_seeds,
        1067,
        m_id,
        0,
    );
    let (e0a, s0a) = derive_mission_attempt_seeds(DEFAULT_ENV_SALT, base_seed, m_id, 0, 0);
    let (e0b, s0b) = derive_mission_attempt_seeds(DEFAULT_ENV_SALT, base_seed, m_id, 0, 0);
    let (e1, s1) = derive_mission_attempt_seeds(DEFAULT_ENV_SALT, base_seed, m_id, 0, 1);
    let (e_ep1, _) = derive_mission_attempt_seeds(DEFAULT_ENV_SALT, base_seed, m_id, 1, 0);
    let (e_salt, s_salt) = derive_mission_attempt_seeds(0x1234_5678, base_seed, m_id, 0, 0);
    let m_ep_seed = derive_mission_episode_seed(DEFAULT_ENV_SALT, base_seed, m_id, 0);
    let (single_e, single_s) = EpisodeRng::derive_isolated_seeds(DEFAULT_ENV_SALT, base_seed, m_id, 0);

    assert_eq!(e0a, e0b);
    assert_eq!(s0a, s0b);
    assert_ne!(e0a, s0a);
    assert_ne!(e0a, e1);
    assert_ne!(s0a, s1);
    assert_ne!(e0a, e_ep1);
    assert_ne!(e0a, e_salt);
    assert_ne!(s0a, s_salt);
    assert_ne!(m_ep_seed, e0a);
    assert_ne!(m_ep_seed, s0a);
    assert_ne!(e0a, single_e);
    assert_ne!(s0a, single_s);
    assert_eq!(MISSION_ENV_SEED_DOMAIN, b"mission-runner-env-v2:");
    assert_eq!(MISSION_SOLVER_SEED_DOMAIN, b"mission-solver-rng-v2:");
}

#[test]
fn test_all_five_wrapped_policy_allocations_unit() {
    // FixedChain (1 shared charge, 2 recipes)
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::Passthrough, MissionType::FixedChain, RecipeRole::Intermediate, 0, 1, 2), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::EvenCap, MissionType::FixedChain, RecipeRole::Intermediate, 0, 1, 2), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapFirst, MissionType::FixedChain, RecipeRole::Intermediate, 0, 1, 2), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapFirst, MissionType::FixedChain, RecipeRole::Final, 1, 1, 1), 0);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapSecond, MissionType::FixedChain, RecipeRole::Intermediate, 0, 1, 2), 0);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapSecond, MissionType::FixedChain, RecipeRole::Final, 1, 1, 1), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::ZeroDuty, MissionType::FixedChain, RecipeRole::Intermediate, 0, 1, 2), 0);

    // FixedMulti U1392 (2 shared charges across 2 crafts)
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::Passthrough, MissionType::FixedMulti, RecipeRole::Repeatable, 0, 2, 2), 2);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::EvenCap, MissionType::FixedMulti, RecipeRole::Repeatable, 0, 2, 2), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::EvenCap, MissionType::FixedMulti, RecipeRole::Repeatable, 1, 1, 1), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapFirst, MissionType::FixedMulti, RecipeRole::Repeatable, 0, 2, 2), 2);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapFirst, MissionType::FixedMulti, RecipeRole::Repeatable, 1, 2, 1), 0);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapSecond, MissionType::FixedMulti, RecipeRole::Repeatable, 0, 2, 2), 0);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::CapSecond, MissionType::FixedMulti, RecipeRole::Repeatable, 1, 2, 1), 2);

    // ScoreTimed3Stage U1396 (4 shared charges)
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::Passthrough, MissionType::ScoreTimed3Stage, RecipeRole::Repeatable, 0, 4, u32::MAX), 4);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::EvenCap, MissionType::ScoreTimed3Stage, RecipeRole::Repeatable, 0, 4, u32::MAX), 1);
    assert_eq!(allocate_craft_charges(EffectiveMissionPolicy::ZeroDuty, MissionType::ScoreTimed3Stage, RecipeRole::Repeatable, 0, 4, u32::MAX), 0);

    // Policy resolution with capabilities
    let v1_caps = SolverCapabilities::default();
    let v2_caps = SolverCapabilities { mission_context: true, time_budget_aware: true };
    assert_eq!(EffectiveMissionPolicy::resolve(MissionPolicy::Auto, v1_caps).unwrap(), EffectiveMissionPolicy::Passthrough);
    assert_eq!(EffectiveMissionPolicy::resolve(MissionPolicy::Auto, v2_caps).unwrap(), EffectiveMissionPolicy::Native);
    assert!(EffectiveMissionPolicy::resolve(MissionPolicy::Native, v1_caps).is_err());
}

#[test]
fn test_u1067_zero_retry_blocking_and_u1065_retry_real_dataset() {
    // Mock step solver: spends StellarSteadyHand if available on step 1, then uses
    // Veneration + WasteNot2 + Groundwork + MasterMend to finish progress with 0 quality
    // (failing reqQ=23000 on U1067 and reqQ=21000 on U1065 -> failed_min_quality).
    let py = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-chain", "solver_name": "Mock Chain",
            "mode": "step", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "Veneration", "WasteNot2", "MasterMend", "Groundwork", "BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        legal = msg["legal_actions"]
        st = msg["state"]
        b = st["buffs"]
        if st["step"] == 1 and "StellarSteadyHand" in legal:
            act = "StellarSteadyHand"
        elif st["durability"] <= 15 and "MasterMend" in legal:
            act = "MasterMend"
        elif b["waste_not"] == 0 and "WasteNot2" in legal:
            act = "WasteNot2"
        elif b["veneration"] == 0 and "Veneration" in legal:
            act = "Veneration"
        elif "Groundwork" in legal:
            act = "Groundwork"
        else:
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act, "solve_wall_us": 50}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py), "mock-chain");
    cfg.only_missions = Some(vec!["U1067".to_string(), "U1065".to_string()]);
    cfg.episodes_mission = 2;
    cfg.mission_policy = MissionPolicy::Passthrough;

    let rep = run_mission_benchmark(&cfg).expect("U1067/U1065 mission benchmark failed");
    assert_eq!(rep.per_mission.len(), 2);

    // U1067 (supply=1 zero-retry): intermediate fails reqQ=23000 -> immediately BlockedAtIntermediate, 1 attempt only, final never tried
    let u1067 = rep.per_mission.iter().find(|m| m.mission_id == 1067).unwrap();
    assert_eq!(u1067.intermediate_block_rate, 1.0);
    assert_eq!(u1067.mission_completion_rate, 0.0);
    assert_eq!(u1067.attempted_crafts_mean, 1.0);
    assert_eq!(u1067.duty_charges_spent_mean, 1.0);
    assert_eq!(u1067.duty_charges_wasted_mean, 0.0);
    assert_eq!(u1067.supply_consumed_mean, 1.0);
    for ep in &u1067.episodes {
        assert_eq!(ep.outcome, MissionOutcome::BlockedAtIntermediate);
        assert_eq!(ep.craft_attempts.len(), 1);
        assert_eq!(ep.craft_attempts[0].recipe_id, 37530);
        assert_eq!(ep.craft_attempts[0].outcome, "failed_min_quality");
    }

    // U1065 (supply=2 allows 1 retry): intermediate fails on attempt 0 -> retries 37526 on attempt 1 -> spends 1st charge on attempt 0, gets 0 on attempt 1!
    let u1065 = rep.per_mission.iter().find(|m| m.mission_id == 1065).unwrap();
    assert_eq!(u1065.intermediate_block_rate, 1.0);
    assert_eq!(u1065.attempted_crafts_mean, 2.0);
    assert_eq!(u1065.supply_consumed_mean, 2.0);
    assert_eq!(u1065.duty_charges_spent_mean, 1.0);
    for ep in &u1065.episodes {
        assert_eq!(ep.outcome, MissionOutcome::BlockedAtIntermediate);
        assert_eq!(ep.craft_attempts.len(), 2);
        assert_eq!(ep.craft_attempts[0].recipe_id, 37526);
        assert_eq!(ep.craft_attempts[0].duty_charges_allocated, 1);
        assert_eq!(ep.craft_attempts[0].duty_charges_spent, 1);
        assert_eq!(ep.craft_attempts[1].recipe_id, 37526);
        assert_eq!(ep.craft_attempts[1].duty_charges_allocated, 0);
        assert_eq!(ep.craft_attempts[1].duty_charges_spent, 0);
    }
}

#[test]
fn test_u1065_retry_then_succeed_to_final_chain_completion() {
    // Build a synthetic lightweight fixed_chain mission (supply=2, ssh=1) in temp_dir:
    // - intermediate requires quality >= 100 (max_progress=100, max_quality=100)
    // - final consumes intermediate (max_progress=100, max_quality=100)
    // Mock solver deliberately fails intermediate on craft 0 (BasicSynthesis only -> quality 0 < 100),
    // then succeeds intermediate on craft 1 (BasicTouch -> BasicSynthesis -> quality >= 100),
    // then finishes final on craft 2 -> MissionOutcome::Completed!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let u1065 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1065)
        .unwrap()
        .clone();
    let mut custom = u1065;
    custom["id"] = json!("synth_u1065_retry_pass");
    for rec in custom["recipes"].as_array_mut().unwrap() {
        rec["max_progress"] = json!(100);
        rec["difficulty"] = json!(100);
        rec["max_quality"] = json!(100);
        rec["target_quality"] = json!(100);
        if rec["role"] == "intermediate" {
            rec["required_quality"] = json!(100);
            rec["min_quality"] = json!(100);
        } else {
            rec["required_quality"] = json!(0);
            rec["min_quality"] = json!(0);
        }
    }
    ds["missions"] = json!([custom]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("retry_pass", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-retry", "solver_name": "Mock Retry",
            "mode": "step", "device": "cpu",
            "supported_actions": ["BasicTouch", "BasicSynthesis", "StellarSteadyHand"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        st = msg["state"]
        # Fail craft #c0 intentionally (0 quality), succeed #c1 (Touch then Synth), succeed #c2 (Touch then Synth)
        if ep.endswith("#c0"):
            act = "BasicSynthesis"
        elif st["quality"] < 100:
            act = "BasicTouch"
        else:
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act, "solve_wall_us": 50}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;

    let mut cfg = base_mission_cfg(py_cmd(py), "mock-retry");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 2;
    cfg.mission_policy = MissionPolicy::CapSecond;

    let rep = run_mission_benchmark(&cfg).expect("retry-then-final benchmark failed");
    let _ = fs::remove_file(&tmp_ds);

    let m = &rep.per_mission[0];
    assert_eq!(m.mission_completion_rate, 1.0);
    assert_eq!(m.intermediate_block_rate, 0.0);
    assert_eq!(m.all_max_quality_rate, 1.0);
    assert_eq!(m.attempted_crafts_mean, 3.0);
    assert_eq!(m.completed_crafts_mean, 1.0);
    assert_eq!(m.supply_consumed_mean, 2.0);
    for ep in &m.episodes {
        assert_eq!(ep.outcome, MissionOutcome::Completed);
        assert_eq!(ep.craft_attempts.len(), 3);
        assert_eq!(ep.craft_attempts[0].role, RecipeRole::Intermediate);
        assert!(!ep.craft_attempts[0].in_game_completed);
        assert_eq!(ep.craft_attempts[0].duty_charges_allocated, 0); // CapSecond withholds from intermediate
        assert_eq!(ep.craft_attempts[1].role, RecipeRole::Intermediate);
        assert!(ep.craft_attempts[1].in_game_completed);
        assert_eq!(ep.craft_attempts[1].duty_charges_allocated, 0);
        assert_eq!(ep.craft_attempts[2].role, RecipeRole::Final);
        assert!(ep.craft_attempts[2].in_game_completed);
        assert_eq!(ep.craft_attempts[2].duty_charges_allocated, 1); // CapSecond releases to final!
    }
}

#[test]
fn test_u1396_240s_timeout_abort_and_non_refunded_charges() {
    // Mock solver on real U1396 (240s, supply=999, ssh=4, D45, P6900):
    // On step 1 of each craft uses StellarSteadyHand if allocated, then loops Observe (2s buff)
    // and BasicSynthesis (3s action) until timeout or completion.
    // Under standard_live (2.2s/3.2s + 5s overhead) vs ideal_gcd (2.0s/3.0s + 3s overhead),
    // verify timeout abort fires at 240s, aborted craft produces 0 output, and charges spent are NOT refunded.
    let py = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-u1396", "solver_name": "Mock U1396",
            "mode": "step", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "Observe", "BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        legal = msg["legal_actions"]
        st = msg["state"]
        if st["step"] == 1 and "StellarSteadyHand" in legal:
            act = "StellarSteadyHand"
        elif st["step"] < 25 and "Observe" in legal:
            act = "Observe"
        else:
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act, "solve_wall_us": 50}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg_live = base_mission_cfg(py_cmd(py), "mock-u1396");
    cfg_live.only_missions = Some(vec!["U1396".to_string()]);
    cfg_live.episodes_mission = 1;
    cfg_live.mission_policy = MissionPolicy::EvenCap;
    cfg_live.timing_model = TimingModelKind::StandardLive;

    let rep_live = run_mission_benchmark(&cfg_live).expect("U1396 standard_live failed");
    let m_live = &rep_live.per_mission[0];
    assert_eq!(m_live.time_limit_sec, 240);
    assert_eq!(m_live.duty_action, MissionDutyActionKind::StellarSteadyHand);
    assert_eq!(m_live.timeout_abort_rate, 1.0);
    let ep_live = &m_live.episodes[0];
    assert_eq!(ep_live.outcome, MissionOutcome::TimeExpired);
    assert!(ep_live.timeout_aborted_crafts >= 1);
    assert!(ep_live.mission_elapsed_sec >= 240.0);
    // The last craft was timeout-aborted: must NOT be counted as completed, and its spent charge is NOT refunded
    let last_attempt = ep_live.craft_attempts.last().unwrap();
    assert!(last_attempt.timeout_aborted);
    assert!(!last_attempt.in_game_completed);
    let sum_spent: u8 = ep_live.craft_attempts.iter().map(|a| a.duty_charges_spent).sum();
    assert_eq!(sum_spent, ep_live.duty_charges_spent);
    assert_eq!(ep_live.duty_charges_spent + ep_live.duty_charges_wasted, 4);
    assert_eq!(last_attempt.duty_charges_spent, 1, "charge spent inside timeout-aborted craft must remain deducted");

    // Compare against ideal_gcd (faster 2.0s/3.0s + 3.0s overhead -> more steps/crafts fit inside 240s)
    let mut cfg_ideal = cfg_live;
    cfg_ideal.timing_model = TimingModelKind::IdealGcd;
    let rep_ideal = run_mission_benchmark(&cfg_ideal).expect("U1396 ideal_gcd failed");
    let ep_ideal = &rep_ideal.per_mission[0].episodes[0];
    assert!(
        ep_ideal.attempted_crafts >= ep_live.attempted_crafts,
        "ideal_gcd ({}) should fit >= crafts than standard_live ({})",
        ep_ideal.attempted_crafts,
        ep_live.attempted_crafts
    );
    assert!(
        ep_ideal.completed_crafts >= ep_live.completed_crafts,
        "ideal_gcd completed ({}) should be >= standard_live ({})",
        ep_ideal.completed_crafts,
        ep_live.completed_crafts
    );
}

#[test]
fn test_realtime_adjusted_shadow_clock_overrun() {
    // Fast synthetic timed mission (time_limit=1s, buff=0.05s, action=0.05s, overhead=0.05s, P=100, Q=100)
    // Mock sleeps 0.20s per step (4x action duration -> 0.15s overrun per step):
    // Primary clock completes ~6 crafts within 1.0s, while shadow clock only finishes <=2 crafts within 1.0s!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    ds["timing_models"]["standard_live"] = json!({
        "buff_sec": 0.05,
        "action_sec": 0.05,
        "craft_overhead_sec": 0.05
    });
    let mut m = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    m["id"] = json!("synth_realtime_shadow");
    m["time_limit_sec"] = json!(1);
    m["recipes"][0]["max_progress"] = json!(100);
    m["recipes"][0]["difficulty"] = json!(100);
    m["recipes"][0]["max_quality"] = json!(100);
    m["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([m]);
    ds["mission_count"] = json!(1);

    let tmp_ds = unique_temp_path("shadow_clock", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "slow-step", "solver_name": "Slow Step",
            "mode": "step", "device": "cpu",
            "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        time.sleep(0.18)
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act, "solve_wall_us": 180000}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py), "slow-step");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.budget_ms = 500;
    cfg.step_timeout_grace_ms = 1000;
    cfg.mission_policy = MissionPolicy::ZeroDuty;

    let rep = run_mission_benchmark(&cfg).expect("shadow clock test failed");
    let _ = fs::remove_file(&tmp_ds);

    let mr = &rep.per_mission[0];
    let ep = &mr.episodes[0];
    assert!(ep.completed_crafts >= 4, "primary clock should complete >=4 crafts, got {}", ep.completed_crafts);
    assert!(ep.gcd_overrun_seconds > 1.0, "expected substantial GCD overrun, got {}", ep.gcd_overrun_seconds);
    assert!(
        ep.realtime_adjusted_completed_crafts < ep.completed_crafts,
        "realtime_adjusted_completed_crafts ({}) must be < primary completed_crafts ({})",
        ep.realtime_adjusted_completed_crafts,
        ep.completed_crafts
    );
    assert!(
        ep.realtime_adjusted_max_quality_crafts < ep.max_quality_crafts,
        "realtime_adjusted_max_quality_crafts ({}) must be < primary ({})",
        ep.realtime_adjusted_max_quality_crafts,
        ep.max_quality_crafts
    );
    assert!(
        ep.realtime_adjusted_quality_sum < ep.cumulative_quality_ratio_sum,
        "realtime_adjusted_quality_sum ({}) must be < primary ({})",
        ep.realtime_adjusted_quality_sum,
        ep.cumulative_quality_ratio_sum
    );
}

#[test]
fn test_macro_mode_caching_and_wrapped_policies_on_u1392() {
    // Mock macro adapter on real U1392 (non-expert 2-craft fixed_multi, supply=2, ssh=2):
    // Returns StellarSteadyHand (if allocated > 0) + BasicSynthesis * 15 so crafts finish cleanly.
    // 1) Under even_cap: Craft 0 gets ssh=1, spends 1 -> Craft 1 gets ssh=1 -> across 3 episodes (6 crafts),
    //    only 1 unique (recipe_id, 1, 0) key -> 1 miss, 5 hits!
    // 2) Under passthrough: Craft 0 gets ssh=2, spends 1 -> Craft 1 gets ssh=1 -> across 3 episodes (6 crafts),
    //    2 unique keys (recipe_id, 2, 0) and (recipe_id, 1, 0) -> 2 misses, 4 hits!
    // 3) Under cap_first / cap_second / zero_duty: verify exact allocated charges!
    let py = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-macro-mission", "solver_name": "Mock Macro Mission",
            "mode": "macro", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "Groundwork", "BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "solve_macro":
        ssh = msg["case"]["recipe"]["stellar_steady_hand_charges"]
        acts = (["StellarSteadyHand"] if ssh > 0 else []) + [
            "Veneration", "WasteNot2", "Groundwork", "Groundwork", "Groundwork", "Groundwork",
            "MasterMend", "Veneration", "Groundwork", "Groundwork"
        ]
        print(json.dumps({
            "req_id": msg["req_id"], "ok": True, "supported": True,
            "actions": acts, "solve_wall_ms": 1.0
        }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    // 1) even_cap
    let mut cfg = base_mission_cfg(py_cmd(py), "mock-macro-mission");
    cfg.only_missions = Some(vec!["U1392".to_string()]);
    cfg.episodes_mission = 3;
    cfg.mission_policy = MissionPolicy::EvenCap;
    let rep_even = run_mission_benchmark(&cfg).expect("macro even_cap failed");
    let m_even = &rep_even.per_mission[0];
    assert_eq!(m_even.mission_completion_rate, 1.0);
    assert_eq!(m_even.completed_crafts_mean, 2.0);
    assert_eq!(m_even.macro_cache_misses, 1);
    assert_eq!(m_even.macro_cache_hits, 5);
    assert_eq!(m_even.duty_charges_spent_mean, 2.0);
    assert_eq!(m_even.duty_charges_wasted_mean, 0.0);

    // 2) passthrough
    cfg.mission_policy = MissionPolicy::Passthrough;
    let rep_pass = run_mission_benchmark(&cfg).expect("macro passthrough failed");
    let m_pass = &rep_pass.per_mission[0];
    assert_eq!(m_pass.macro_cache_misses, 2);
    assert_eq!(m_pass.macro_cache_hits, 4);
    assert_eq!(m_pass.episodes[0].craft_attempts[0].duty_charges_allocated, 2);
    assert_eq!(m_pass.episodes[0].craft_attempts[1].duty_charges_allocated, 1);

    // 3) cap_first
    cfg.mission_policy = MissionPolicy::CapFirst;
    let rep_first = run_mission_benchmark(&cfg).expect("macro cap_first failed");
    assert_eq!(rep_first.per_mission[0].episodes[0].craft_attempts[0].duty_charges_allocated, 2);
    assert_eq!(rep_first.per_mission[0].episodes[0].craft_attempts[1].duty_charges_allocated, 0);

    // 4) cap_second
    cfg.mission_policy = MissionPolicy::CapSecond;
    let rep_second = run_mission_benchmark(&cfg).expect("macro cap_second failed");
    assert_eq!(rep_second.per_mission[0].episodes[0].craft_attempts[0].duty_charges_allocated, 0);
    assert_eq!(rep_second.per_mission[0].episodes[0].craft_attempts[1].duty_charges_allocated, 2);

    // 5) zero_duty
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    let rep_zero = run_mission_benchmark(&cfg).expect("macro zero_duty failed");
    assert_eq!(rep_zero.per_mission[0].duty_charges_spent_mean, 0.0);
    assert_eq!(rep_zero.per_mission[0].duty_charges_wasted_mean, 2.0);
    assert_eq!(rep_zero.per_mission[0].macro_cache_misses, 1);
    assert_eq!(rep_zero.per_mission[0].macro_cache_hits, 5);
}

#[test]
fn test_protocol_v2_native_handshake_and_mission_context_passthrough() {
    let trace_path = unique_temp_path("v2_trace", "json");
    let py = format!(
        r#"
import json, sys
trace = {{"mission_starts": [], "episode_starts": [], "steps": [], "mission_ends": []}}
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "mock-v2-native", "solver_name": "Mock V2 Native",
            "mode": "step", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "Groundwork", "BasicSynthesis"],
            "version": "2.0",
            "capabilities": {{"mission_context": True, "time_budget_aware": True}}
        }}), flush=True)
    elif op == "mission_start":
        trace["mission_starts"].append({{
            "mission_id": msg["mission_id"],
            "mission_unit_id": msg["mission_unit_id"],
            "total_duty_charges": msg["mission_spec"]["total_duty_charges"],
            "mission_seed": msg["mission_seed"],
        }})
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "episode_start":
        trace["episode_starts"].append({{
            "episode_id": msg["episode_id"],
            "mission_context": msg.get("mission_context"),
        }})
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "step":
        ctx = msg.get("mission_context")
        st = msg["state"]
        trace["steps"].append({{
            "craft_attempt_idx": ctx["craft_attempt_idx"],
            "remaining_duty_charges": ctx["remaining_duty_charges"],
            "mission_elapsed_sec": ctx["mission_elapsed_sec"],
            "step": st["step"],
        }})
        legal = msg["legal_actions"]
        b = st["buffs"]
        # Use StellarSteadyHand once on craft 0 step 1, then Veneration + WasteNot2 + Groundwork to complete
        if ctx["craft_attempt_idx"] == 0 and st["step"] == 1 and "StellarSteadyHand" in legal:
            act = "StellarSteadyHand"
        elif st["durability"] <= 15 and "MasterMend" in legal:
            act = "MasterMend"
        elif b["waste_not"] == 0 and "WasteNot2" in legal:
            act = "WasteNot2"
        elif b["veneration"] == 0 and "Veneration" in legal:
            act = "Veneration"
        elif "Groundwork" in legal:
            act = "Groundwork"
        else:
            act = "BasicSynthesis"
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "action": act, "solve_wall_us": 50}}), flush=True)
    elif op == "episode_end":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "mission_end":
        trace["mission_ends"].append({{
            "mission_id": msg["mission_id"],
            "outcome": msg["outcome"],
            "summary": msg["summary"],
        }})
        with open({trace:?}, "w") as f:
            json.dump(trace, f)
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"#,
        trace = trace_path.to_string_lossy()
    );

    let mut cfg = base_mission_cfg(py_cmd(&py), "mock-v2-native");
    cfg.only_missions = Some(vec!["U1392".to_string()]);
    cfg.episodes_mission = 1;
    cfg.mission_policy = MissionPolicy::Auto; // auto must select Native!

    let rep = run_mission_benchmark(&cfg).expect("v2 native mission benchmark failed");
    assert_eq!(rep.meta.mission_policy_effective, EffectiveMissionPolicy::Native);
    assert!(rep.meta.solver_capabilities.mission_context);
    assert!(rep.meta.solver_capabilities.time_budget_aware);
    assert_eq!(rep.per_mission[0].mission_completion_rate, 1.0);
    assert_eq!(rep.per_mission[0].completed_crafts_mean, 2.0);
    assert_eq!(rep.per_mission[0].duty_charges_spent_mean, 1.0);
    assert_eq!(rep.per_mission[0].duty_charges_wasted_mean, 1.0);

    let trace: Value = serde_json::from_str(&fs::read_to_string(&trace_path).unwrap()).unwrap();
    let _ = fs::remove_file(&trace_path);

    assert_eq!(trace["mission_starts"].as_array().unwrap().len(), 1);
    assert_eq!(trace["mission_starts"][0]["mission_unit_id"], 1392);
    assert_eq!(trace["mission_starts"][0]["total_duty_charges"], 2);
    assert_eq!(trace["episode_starts"].as_array().unwrap().len(), 2);
    assert_eq!(trace["episode_starts"][0]["mission_context"]["craft_attempt_idx"], 0);
    assert_eq!(trace["episode_starts"][0]["mission_context"]["remaining_duty_charges"], 2);
    assert_eq!(trace["episode_starts"][1]["mission_context"]["craft_attempt_idx"], 1);
    assert_eq!(trace["episode_starts"][1]["mission_context"]["remaining_duty_charges"], 1);

    // Check live remaining_duty_charges decrement and mission_elapsed_sec progression across steps
    let steps = trace["steps"].as_array().unwrap();
    assert_eq!(steps[0]["remaining_duty_charges"], 2);
    assert_eq!(steps[1]["remaining_duty_charges"], 1);
    assert!(
        steps[1]["mission_elapsed_sec"].as_f64().unwrap()
            > steps[0]["mission_elapsed_sec"].as_f64().unwrap()
    );
    assert_eq!(trace["mission_ends"].as_array().unwrap().len(), 1);
    assert_eq!(trace["mission_ends"][0]["outcome"], "completed");
    assert_eq!(trace["mission_ends"][0]["summary"]["completed_crafts"], 2);
    assert_eq!(trace["mission_ends"][0]["summary"]["duty_charges_spent"], 1);

    // Also verify forcing --mission-policy native on a v1 adapter fails cleanly
    let py_v1 = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("op") == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "v1-only", "solver_name": "V1 Only",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif msg.get("op") == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_v1_native = base_mission_cfg(py_cmd(py_v1), "v1-only");
    cfg_v1_native.only_missions = Some(vec!["U1392".to_string()]);
    cfg_v1_native.mission_policy = MissionPolicy::Native;
    let err = run_mission_benchmark(&cfg_v1_native).unwrap_err();
    assert!(
        err.to_string().contains("capabilities.mission_context=true"),
        "unexpected error: {err}"
    );
}
