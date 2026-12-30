use bench_runner::dataset::{CaseResolutionOptions, DatasetFile};
use bench_runner::evaluator::{RunConfig, run_benchmark};
use bench_runner::mission::{
    EffectiveMissionPolicy, ItemEvalKind, MISSION_ENV_SEED_DOMAIN, MISSION_HQ_ROLL_SEED_DOMAIN,
    MISSION_SOLVER_SEED_DOMAIN, MissionDatasetFile, MissionDutyActionKind, MissionOutcome,
    MissionPolicy, MissionRank, MissionResolutionOptions, MissionRunConfig, MissionType,
    RecipeRole, ScoringRule, TimingModelKind, allocate_craft_charges, compute_collectability_tiers,
    derive_mission_attempt_seeds, derive_mission_episode_seed, derive_mission_hq_roll_seed,
    run_mission_benchmark, score_item,
};
use bench_runner::protocol::SolverCapabilities;
use bench_runner::rng::{DEFAULT_ENV_SALT, EpisodeRng};
use bench_runner::sim::{OrbModelOverride, SimEngine, SimState};
use serde_json::{Value, json};
use std::fs;
use std::path::{Path, PathBuf};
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
        pin_cores: None,
        episode_range: None,
    }
}

#[test]
fn test_single_craft_duty_charge_cap_resolution_and_report_meta() {
    // Build a temporary single-craft dataset with synthetic duty_actions (SSH=4, MM=4, SSH=2)
    // so --duty-charge-cap stays tested after cosmic recipes moved out of recipes_2x_to_7x.json.
    let mut raw_ds: Value =
        serde_json::from_str(&fs::read_to_string(single_dataset_path()).unwrap()).unwrap();
    let base_rec = raw_ds["recipes"]
        .as_array()
        .unwrap()
        .iter()
        .find(|r| r["id"] == "dt_7_0_normal_lv100")
        .unwrap()
        .clone();
    let mut r_ssh4_val = base_rec.clone();
    r_ssh4_val["id"] = json!("synth_duty_ssh4");
    r_ssh4_val["is_cosmic"] = json!(true);
    r_ssh4_val["duty_actions"] = json!([{"action_id": 46843, "action": "stellar_steady_hand", "charges": 4}]);
    let mut r_mm4_val = base_rec.clone();
    r_mm4_val["id"] = json!("synth_duty_mm4");
    r_mm4_val["is_cosmic"] = json!(true);
    r_mm4_val["duty_actions"] = json!([{"action_id": 41269, "action": "material_miracle", "charges": 4}]);
    let mut r_ssh2_val = base_rec;
    r_ssh2_val["id"] = json!("synth_duty_ssh2");
    r_ssh2_val["is_cosmic"] = json!(true);
    r_ssh2_val["duty_actions"] = json!([{"action_id": 46843, "action": "stellar_steady_hand", "charges": 2}]);
    raw_ds["recipes"] = json!([r_ssh4_val, r_mm4_val, r_ssh2_val]);
    raw_ds["recipe_count"] = json!(3);
    let tmp_ds_path = unique_temp_path("single_duty_cap_ds", "json");
    fs::write(&tmp_ds_path, serde_json::to_string_pretty(&raw_ds).unwrap()).unwrap();

    let ds = DatasetFile::load(&tmp_ds_path).expect("single dataset load failed");
    let ssh4 = (0usize, &ds.recipes[0]);
    let mm4 = (1usize, &ds.recipes[1]);
    let ssh2 = (2usize, &ds.recipes[2]);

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
        dataset_path: tmp_ds_path.clone(),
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
            "synth_duty_ssh4".to_string(),
            "synth_duty_mm4".to_string(),
        ]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: Some(1),
        pin_cores: None,
        episode_range: None,
    };

    let rep = run_benchmark(&cfg).expect("duty_charge_cap benchmark failed");
    assert_eq!(rep.meta.duty_charge_cap, Some(1));
    let seen: Value = serde_json::from_str(&fs::read_to_string(&capture_path).unwrap()).unwrap();
    assert_eq!(seen["synth_duty_ssh4"], json!([1, 0]));
    assert_eq!(seen["synth_duty_mm4"], json!([0, 1]));
    let _ = fs::remove_file(&capture_path);
    let _ = fs::remove_file(&tmp_ds_path);
}

#[test]
fn test_load_real_cosmic_missions_all_profiles_timings_and_orb_overrides() {
    let ds = MissionDatasetFile::load(&mission_dataset_path()).expect("mission dataset load failed");
    assert_eq!(ds.missions.len(), 10);
    assert_eq!(ds.mission_count, 10);

    for profile in ["era_bis", "current_lv100_175tool", "era_bis_bare"] {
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
                if profile == "era_bis_bare" {
                    if m.mission_id == 31 {
                        assert_eq!(res.resolved_profile_key, "e71_pen_no_ns_150");
                        assert_eq!(res.recipes[0].crafter_spec.craftsmanship, 5425);
                        assert_eq!(res.recipes[0].crafter_spec.control, 5098);
                        assert_eq!(res.recipes[0].crafter_spec.max_cp, 628);
                    } else {
                        assert_eq!(res.resolved_profile_key, "e73_pen_no_ns_150");
                        assert_eq!(res.recipes[0].crafter_spec.craftsmanship, 5811);
                        assert_eq!(res.recipes[0].crafter_spec.control, 5461);
                        assert_eq!(res.recipes[0].crafter_spec.max_cp, 649);
                    }
                }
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
    let v2_caps = SolverCapabilities {
        mission_context: true,
        time_budget_aware: true,
        ..SolverCapabilities::default()
    };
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
        assert_eq!(ep.crafts.len(), 1);
        assert_eq!(ep.crafts[0].recipe_id, 37530);
        assert_eq!(ep.crafts[0].outcome, "failed_min_quality");
    }

    // U1065 (supply=2 allows 1 retry): intermediate fails on attempt 0 -> retries 37526 on attempt 1 -> spends 1st charge on attempt 0, gets 0 on attempt 1!
    let u1065 = rep.per_mission.iter().find(|m| m.mission_id == 1065).unwrap();
    assert_eq!(u1065.intermediate_block_rate, 1.0);
    assert_eq!(u1065.attempted_crafts_mean, 2.0);
    assert_eq!(u1065.supply_consumed_mean, 2.0);
    assert_eq!(u1065.duty_charges_spent_mean, 1.0);
    for ep in &u1065.episodes {
        assert_eq!(ep.outcome, MissionOutcome::BlockedAtIntermediate);
        assert_eq!(ep.crafts.len(), 2);
        assert_eq!(ep.crafts[0].recipe_id, 37526);
        assert_eq!(ep.crafts[0].duty_charges_allocated, 1);
        assert_eq!(ep.crafts[0].duty_charges_spent, 1);
        assert_eq!(ep.crafts[1].recipe_id, 37526);
        assert_eq!(ep.crafts[1].duty_charges_allocated, 0);
        assert_eq!(ep.crafts[1].duty_charges_spent, 0);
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
    assert_eq!(m.per_recipe_stats.len(), 2);
    assert_eq!(m.per_recipe_stats[0].role, RecipeRole::Intermediate);
    assert_eq!(m.per_recipe_stats[0].attempts, 4);
    assert_eq!(m.per_recipe_stats[0].completions, 2);
    assert!((m.per_recipe_stats[0].completion_rate - 0.5).abs() < 1e-9);
    assert_eq!(m.per_recipe_stats[1].role, RecipeRole::Final);
    assert_eq!(m.per_recipe_stats[1].attempts, 2);
    assert_eq!(m.per_recipe_stats[1].completions, 2);
    assert!((m.per_recipe_stats[1].arrival_rate - 1.0).abs() < 1e-9);
    assert!((m.per_recipe_stats[1].max_quality_rate - 1.0).abs() < 1e-9);
    for ep in &m.episodes {
        assert_eq!(ep.outcome, MissionOutcome::Completed);
        assert_eq!(ep.crafts.len(), 3);
        assert_eq!(ep.crafts[0].role, RecipeRole::Intermediate);
        assert!(!ep.crafts[0].in_game_completed);
        assert_eq!(ep.crafts[0].duty_charges_allocated, 0); // CapSecond withholds from intermediate
        assert_eq!(ep.crafts[1].role, RecipeRole::Intermediate);
        assert!(ep.crafts[1].in_game_completed);
        assert_eq!(ep.crafts[1].duty_charges_allocated, 0);
        assert_eq!(ep.crafts[2].role, RecipeRole::Final);
        assert!(ep.crafts[2].in_game_completed);
        assert_eq!(ep.crafts[2].duty_charges_allocated, 1); // CapSecond releases to final!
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
    let last_attempt = ep_live.crafts.last().unwrap();
    assert!(last_attempt.timeout_aborted);
    assert!(!last_attempt.in_game_completed);
    let sum_spent: u8 = ep_live.crafts.iter().map(|a| a.duty_charges_spent).sum();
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
    m["stages"] = json!([]);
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
    assert_eq!(m_pass.episodes[0].crafts[0].duty_charges_allocated, 2);
    assert_eq!(m_pass.episodes[0].crafts[1].duty_charges_allocated, 1);

    // 3) cap_first
    cfg.mission_policy = MissionPolicy::CapFirst;
    let rep_first = run_mission_benchmark(&cfg).expect("macro cap_first failed");
    assert_eq!(rep_first.per_mission[0].episodes[0].crafts[0].duty_charges_allocated, 2);
    assert_eq!(rep_first.per_mission[0].episodes[0].crafts[1].duty_charges_allocated, 0);

    // 4) cap_second
    cfg.mission_policy = MissionPolicy::CapSecond;
    let rep_second = run_mission_benchmark(&cfg).expect("macro cap_second failed");
    assert_eq!(rep_second.per_mission[0].episodes[0].crafts[0].duty_charges_allocated, 0);
    assert_eq!(rep_second.per_mission[0].episodes[0].crafts[1].duty_charges_allocated, 2);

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
            "bronze_score": msg["mission_spec"].get("bronze_score"),
            "gold_score": msg["mission_spec"].get("gold_score"),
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
    assert_eq!(trace["mission_starts"][0]["bronze_score"], 0);
    assert_eq!(trace["mission_starts"][0]["gold_score"], 2000);
    assert_eq!(trace["episode_starts"].as_array().unwrap().len(), 2);
    assert_eq!(trace["episode_starts"][0]["mission_context"]["bronze_score"], 0);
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

#[test]
fn test_h1_limited_multi_score_all_fail_outcome_out_of_supply() {
    // On real U1060 (limited_multi_score, supply=2), mock solver hits max_steps=3 on both crafts
    // (0 completed deliverable crafts). Verify outcome is OutOfSupply (NOT Completed),
    // out_of_supply_rate == 1.0, mission_completed == false, and native mission_end receives "out_of_supply".
    let end_trace = unique_temp_path("h1_end", "json");
    let py = format!(
        r#"
import json, sys
outcomes = []
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "h1-fail", "solver_name": "H1 Fail",
            "mode": "step", "device": "cpu", "supported_actions": ["Observe"],
            "version": "2.0", "capabilities": {{"mission_context": True, "time_budget_aware": False}}
        }}), flush=True)
    elif op == "mission_start":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "episode_start":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "step":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "action": "Observe"}}), flush=True)
    elif op == "episode_end":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "mission_end":
        outcomes.append(msg["outcome"])
        with open({trace:?}, "w") as f:
            json.dump(outcomes, f)
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"#,
        trace = end_trace.to_string_lossy()
    );

    let mut cfg = base_mission_cfg(py_cmd(&py), "h1-fail");
    cfg.only_missions = Some(vec!["U1060".to_string()]);
    cfg.episodes_mission = 2;
    cfg.max_steps = 3;
    cfg.mission_policy = MissionPolicy::Auto;

    let rep = run_mission_benchmark(&cfg).expect("H1 test run failed");
    let m = &rep.per_mission[0];
    assert_eq!(m.mission_completion_rate, 0.0);
    assert_eq!(m.out_of_supply_rate, 1.0);
    for ep in &m.episodes {
        assert_eq!(ep.outcome, MissionOutcome::OutOfSupply);
        assert!(!ep.mission_completed);
        assert_eq!(ep.completed_crafts, 0);
        assert_eq!(ep.attempted_crafts, 2);
    }
    let outcomes: Vec<String> =
        serde_json::from_str(&fs::read_to_string(&end_trace).unwrap()).unwrap();
    let _ = fs::remove_file(&end_trace);
    assert_eq!(outcomes, vec!["out_of_supply", "out_of_supply"]);
}

#[test]
fn test_h2_macro_transient_crash_not_cached_and_graceful_timeout_consistent() {
    // Part A: Transient crash on first solve_macro (ep 0), then healthy on respawn (ep 1).
    let marker = unique_temp_path("h2_crash_marker", "txt");
    let py_crash_once = format!(
        r#"
import json, os, sys
marker = {marker:?}
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "h2-crash-once", "solver_name": "H2 Crash Once",
            "mode": "macro", "device": "cpu", "supported_actions": ["Veneration", "WasteNot2", "MasterMend", "Groundwork"],
            "version": "1.0"
        }}), flush=True)
    elif op == "solve_macro":
        if not os.path.exists(marker):
            with open(marker, "w") as f:
                f.write("crashed")
            print("CORRUPT_JSON_CRASH", flush=True)
            sys.exit(1)
        print(json.dumps({{
            "req_id": msg["req_id"], "ok": True, "supported": True,
            "actions": ["Veneration", "WasteNot2", "Groundwork", "Groundwork", "Groundwork", "Groundwork", "MasterMend", "Veneration", "Groundwork", "Groundwork"],
            "solve_wall_ms": 1.0
        }}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"#,
        marker = marker.to_string_lossy()
    );

    let mut cfg = base_mission_cfg(py_cmd(&py_crash_once), "h2-crash-once");
    cfg.only_missions = Some(vec!["U1392".to_string()]);
    cfg.episodes_mission = 2;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    let rep = run_mission_benchmark(&cfg).expect("H2 crash-once failed");
    let _ = fs::remove_file(&marker);
    let m = &rep.per_mission[0];
    assert_eq!(m.episodes[0].outcome, MissionOutcome::AbortedError);
    assert_eq!(m.episodes[0].attempted_crafts, 1);
    assert_eq!(m.episodes[1].outcome, MissionOutcome::Completed);
    assert_eq!(m.episodes[1].completed_crafts, 2);
    assert_eq!(m.macro_cache_misses, 2, "transient crash must NOT be cached; ep 1 must re-call solve_macro");
    assert_eq!(m.macro_cache_hits, 1, "only ep 1 craft 1 hits the valid cached macro");

    // Part B: Graceful macro timeout on U1392 across 3 episodes -> consistent OutOfSupply across all 3 episodes,
    // 0 false macro_cache_hits, and only 1 solve_macro call (short-circuited cleanly).
    let py_timeout = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h2-timeout", "solver_name": "H2 Timeout",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        print(json.dumps({
            "req_id": msg["req_id"], "ok": True, "supported": True,
            "actions": [], "reason": "timeout", "truncated": True, "timed_out": True
        }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_t = base_mission_cfg(py_cmd(py_timeout), "h2-timeout");
    cfg_t.only_missions = Some(vec!["U1392".to_string()]);
    cfg_t.episodes_mission = 3;
    cfg_t.mission_policy = MissionPolicy::ZeroDuty;
    let rep_t = run_mission_benchmark(&cfg_t).expect("H2 graceful timeout failed");
    let mt = &rep_t.per_mission[0];
    assert_eq!(mt.macro_cache_misses, 1);
    assert_eq!(mt.macro_cache_hits, 0, "graceful timeout must NOT increment macro_cache_hits");
    // H2 fix: deterministic identical timeout key (37984, 0, 0) stops spinning within each episode (1 per ep = 3 total)
    assert_eq!(mt.timeout_count, 3);
    for ep in &mt.episodes {
        assert_eq!(ep.outcome, MissionOutcome::OutOfSupply);
        assert_eq!(ep.attempted_crafts, 1);
    }
}

#[test]
fn test_h3_respawn_kill_retires_cpu_ticks_on_step_timeout() {
    // Burn CPU for ~50ms then sleep past step timeout so run_craft_step triggers respawn_kill(..., monitor).
    // Verify ProcWindowMonitor captured the retired process's CPU ticks (> 10ms) before SIGKILL.
    let py = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h3-burn", "solver_name": "H3 Burn",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        t0 = time.monotonic()
        acc = 0
        while time.monotonic() - t0 < 0.06:
            acc = (acc + 1) & 0xFFFF
        time.sleep(0.5)
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg = base_mission_cfg(py_cmd(py), "h3-burn");
    cfg.only_missions = Some(vec!["U1067".to_string()]);
    cfg.episodes_mission = 2;
    cfg.budget_ms = 50;
    cfg.step_timeout_grace_ms = 100; // 150ms hard timeout after ~60ms CPU burn
    let rep = run_mission_benchmark(&cfg).expect("H3 burn test failed");
    let m = &rep.per_mission[0];
    assert_eq!(m.timeout_count, 2);
    assert!(
        m.cpu_core_ms_per_mission >= 20.0,
        "retired CPU ticks before kill_tree must be preserved, got {:.2}ms",
        m.cpu_core_ms_per_mission
    );
}

#[test]
fn test_m1_exact_240s_and_235s_plus_5s_integer_ms_boundaries() {
    // Under standard_live (2.2s buff, 3.2s action, 5.0s overhead):
    // 1) 6 Observe (2.2s) + 9 BasicSynthesis (3.2s) + 5.0s overhead = 47.0s EXACT per craft.
    //    5 crafts = 235.0s EXACT (IEEE-754 float sum drifts to 234.99999999999966!).
    //    Remaining time is EXACTLY 5.0s == craft_overhead_sec -> must STOP cleanly after 5 crafts (0 aborted crafts)!
    // 2) 5 Observe (2.2s) + 10 BasicSynthesis (3.2s) + 5.0s overhead = 48.0s EXACT per craft.
    //    5 crafts = 240.0s EXACT!
    //    - If craft #5 completes on the 10th BasicSynthesis right at 240.0s -> 5 completed, 0 aborted!
    //    - If craft #5 is NOT terminal at 240.0s -> immediately aborts at 240.0s (no extra step to 243.2s)!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let base_u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();

    // Base progress on era_bis_7_3 for r774 (pDiv=170, pMod=90) is 309; BasicSynthesis (120%) gives 370 progress/step.
    // Case 1: max_progress = 370 * 9 = 3330 (finishes on 9th BasicSynthesis), max_durability = 120
    let mut m_235 = base_u1396.clone();
    m_235["id"] = json!("m1_exact_235_plus_5");
    m_235["time_limit_sec"] = json!(240);
    m_235["recipes"][0]["id"] = json!("m1_exact_235_plus_5_r38199");
    m_235["recipes"][0]["max_progress"] = json!(3330);
    m_235["recipes"][0]["difficulty"] = json!(3330);
    m_235["recipes"][0]["durability"] = json!(120);

    // Case 2a: max_progress = 370 * 10 = 3700 (finishes on 10th BasicSynthesis -> 48.0s * 5 = 240.0s exact!)
    let mut m_240_pass = base_u1396.clone();
    m_240_pass["id"] = json!("m1_exact_240_terminal");
    m_240_pass["time_limit_sec"] = json!(240);
    m_240_pass["recipes"][0]["id"] = json!("m1_exact_240_terminal_r38199");
    m_240_pass["recipes"][0]["max_progress"] = json!(3700);
    m_240_pass["recipes"][0]["difficulty"] = json!(3700);
    m_240_pass["recipes"][0]["durability"] = json!(120);

    // Case 2b: max_progress = 370 * 11 = 4070 (NOT terminal after 10th BasicSynthesis at 48.0s exact -> abort right at 48.0s!)
    let mut m_240_abort = base_u1396;
    m_240_abort["id"] = json!("m1_exact_240_nonterminal");
    m_240_abort["time_limit_sec"] = json!(48);
    m_240_abort["recipes"][0]["id"] = json!("m1_exact_240_nonterminal_r38199");
    m_240_abort["recipes"][0]["max_progress"] = json!(4070);
    m_240_abort["recipes"][0]["difficulty"] = json!(4070);
    m_240_abort["recipes"][0]["durability"] = json!(120);

    ds["missions"] = json!([m_235, m_240_pass, m_240_abort]);
    ds["mission_count"] = json!(3);
    let tmp_ds = unique_temp_path("m1_boundaries", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r#"
import json, sys
obs_target = 6
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m1-exact", "solver_name": "M1 Exact",
            "mode": "step", "device": "cpu", "supported_actions": ["Observe", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        cid = msg["case"]["id"]
        obs_target = 6 if "235" in cid else 5
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        act = "Observe" if msg["state"]["step"] <= obs_target else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py), "m1-exact");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.timing_model = TimingModelKind::StandardLive;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    cfg.condition_model_override = Some("deterministic_normal".to_string());

    let rep = run_mission_benchmark(&cfg).expect("M1 boundary benchmark failed");
    let _ = fs::remove_file(&tmp_ds);

    // 1) 235.0s + 5.0s == 240.0s: exactly 5 crafts attempted & completed, 0 aborted, elapsed == 235.0
    let ep_235 = &rep.per_mission[0].episodes[0];
    assert_eq!(ep_235.attempted_crafts, 5, "must not open a 6th craft when remaining == 5.0s");
    assert_eq!(ep_235.completed_crafts, 5);
    assert_eq!(ep_235.timeout_aborted_crafts, 0);
    assert_eq!(ep_235.outcome, MissionOutcome::TimeExpired);
    assert!((ep_235.mission_elapsed_sec - 235.0).abs() < 1e-12);

    // 2a) 240.0s exact terminal: 5 crafts completed right on 240.0s, 0 aborted
    let ep_240_ok = &rep.per_mission[1].episodes[0];
    assert_eq!(ep_240_ok.attempted_crafts, 5);
    assert_eq!(ep_240_ok.completed_crafts, 5);
    assert_eq!(ep_240_ok.timeout_aborted_crafts, 0);
    assert!((ep_240_ok.mission_elapsed_sec - 240.0).abs() < 1e-12);

    // 2b) 48.0s exact non-terminal: aborts right at 48.0s (15 steps: 5 Observe + 10 BasicSynthesis), NO 16th step!
    let ep_abort = &rep.per_mission[2].episodes[0];
    assert_eq!(ep_abort.attempted_crafts, 1);
    assert_eq!(ep_abort.completed_crafts, 0);
    assert_eq!(ep_abort.timeout_aborted_crafts, 1);
    assert_eq!(ep_abort.crafts[0].steps, 15);
    assert!((ep_abort.mission_elapsed_sec - 48.0).abs() < 1e-12);
}

#[test]
fn test_m2_prev_window_sec_alignment_episode_start_and_macro_miss_overrun() {
    // Part A: Step mode prev_window_sec alignment + craft_idx > 0 episode_start overrun.
    // Timing: buff_sec = 0.05, action_sec = 0.30, craft_overhead_sec = 0.05.
    // On craft 0: step 1 is Observe (fast, 0.05s buff window); step 2 sleeps 0.20s then chooses BasicSynthesis (0.30s action).
    // Under prev_window_sec alignment, step 2 overrun = 0.20 - 0.05 = 0.15s (whereas old buggy act_sec formula gave 0.0s!).
    // On craft 1: episode_start sleeps 0.20s (> 0.05s overhead -> +0.15s overrun!).
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    ds["timing_models"]["standard_live"] = json!({
        "buff_sec": 0.05,
        "action_sec": 0.30,
        "craft_overhead_sec": 0.05
    });
    let mut m = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1392)
        .unwrap()
        .clone();
    m["id"] = json!("m2_window_test");
    m["recipes"][0]["max_progress"] = json!(100);
    m["recipes"][0]["difficulty"] = json!(100);
    ds["missions"] = json!([m]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("m2_window", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py_step = r##"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m2-step", "solver_name": "M2 Step",
            "mode": "step", "device": "cpu", "supported_actions": ["Observe", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        if msg["episode_id"].endswith("#c1"):
            time.sleep(0.20)
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        if msg["state"]["step"] == 1:
            act = "Observe"
        else:
            if msg["episode_id"].endswith("#c0"):
                time.sleep(0.20)
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;

    let mut cfg_s = base_mission_cfg(py_cmd(py_step), "m2-step");
    cfg_s.mission_dataset_path = tmp_ds.clone();
    cfg_s.episodes_mission = 1;
    cfg_s.budget_ms = 500;
    cfg_s.step_timeout_grace_ms = 1000;
    cfg_s.mission_policy = MissionPolicy::ZeroDuty;
    let rep_s = run_mission_benchmark(&cfg_s).expect("M2 step test failed");
    let ep_s = &rep_s.per_mission[0].episodes[0];
    // Craft 0 step 2 overrun (~0.15s) + Craft 1 episode_start overrun (~0.15s) => ~0.30s total
    assert!(
        ep_s.gcd_overrun_seconds >= 0.25,
        "expected prev_window_sec + craft_idx>0 episode_start overrun >= 0.25s, got {:.4}s",
        ep_s.gcd_overrun_seconds
    );

    // Part B: Macro mode macro_solve_wall_ms & craft_idx > 0 cache-miss overrun (passthrough ssh 2 -> 1).
    let py_macro = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m2-macro", "solver_name": "M2 Macro",
            "mode": "macro", "device": "cpu", "supported_actions": ["StellarSteadyHand", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        time.sleep(0.15)
        ssh = msg["case"]["recipe"]["stellar_steady_hand_charges"]
        acts = (["StellarSteadyHand"] if ssh > 0 else []) + ["BasicSynthesis"]
        print(json.dumps({
            "req_id": msg["req_id"], "ok": True, "supported": True, "actions": acts
        }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_m = base_mission_cfg(py_cmd(py_macro), "m2-macro");
    cfg_m.mission_dataset_path = tmp_ds.clone();
    cfg_m.episodes_mission = 1;
    cfg_m.mission_policy = MissionPolicy::Passthrough;
    let rep_m = run_mission_benchmark(&cfg_m).expect("M2 macro test failed");
    let _ = fs::remove_file(&tmp_ds);
    let mr = &rep_m.per_mission[0];
    assert_eq!(mr.macro_cache_misses, 2);
    assert!(
        mr.macro_solve_wall_ms.unwrap_or(0.0) >= 250.0,
        "expected macro_solve_wall_ms >= 250ms, got {:?}",
        mr.macro_solve_wall_ms
    );
    assert!(
        mr.episodes[0].gcd_overrun_seconds >= 0.08,
        "craft_idx=1 macro cache miss (150ms > 50ms overhead) must add >=0.08s overrun, got {:.4}s",
        mr.episodes[0].gcd_overrun_seconds
    );
}

#[test]
fn test_m3_malformed_mission_rejected_and_spawn_circuit_breaker() {
    // 1) Empty deliverables / missing Final in fixed_chain rejected cleanly with Err (no panic)
    let mut ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    let opts = MissionResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Dataset,
        timing_model: TimingModelKind::StandardLive,
    };
    let mut bad_deliv = ds.missions[0].clone();
    bad_deliv.deliverables.clear();
    assert!(ds.resolve_mission(&bad_deliv, &opts).is_err());

    let mut bad_chain = ds
        .missions
        .iter()
        .find(|m| m.mission_type == MissionType::FixedChain)
        .unwrap()
        .clone();
    bad_chain.recipes.retain(|r| r.role != RecipeRole::Final);
    assert!(ds.resolve_mission(&bad_chain, &opts).is_err());

    ds.missions[0].recipes.clear();
    assert!(ds.resolve_mission(&ds.missions[0], &opts).is_err());

    // 2) Consecutive spawn failure circuit breaker stops after 2 failed respawns instead of looping 10 episodes
    let spawn_count = unique_temp_path("m3_spawns", "txt");
    let py_die_after_first = format!(
        r#"
import json, os, sys
p = {path:?}
cnt = int(open(p).read()) if os.path.exists(p) else 0
with open(p, "w") as f:
    f.write(str(cnt + 1))
if cnt >= 1:
    sys.exit(1)
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "m3-die", "solver_name": "M3 Die",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }}), flush=True)
    elif op == "episode_start":
        # Crash immediately on ep 0 so ep 1 & ep 2 try to respawn and fail -> circuit breaker trips!
        sys.exit(1)
"#,
        path = spawn_count.to_string_lossy()
    );

    let mut cfg = base_mission_cfg(py_cmd(&py_die_after_first), "m3-die");
    cfg.only_missions = Some(vec!["U1067".to_string()]);
    cfg.episodes_mission = 10;
    cfg.hello_timeout_ms = 2000;
    let rep = run_mission_benchmark(&cfg).expect("M3 circuit breaker test failed");
    let _ = fs::remove_file(&spawn_count);
    // Ep 0 crashes (1) + ep 1 respawn fails (2) + ep 2 respawn fails (3, trips >=2 circuit breaker) -> stops at 3 << 10!
    assert_eq!(
        rep.per_mission[0].episodes_run, 3,
        "consecutive_spawn_failures >= 2 must break early instead of running all 10 episodes"
    );
}

#[test]
fn test_m4_fixed_multi_even_cap_retry_per_recipe_stats_native_unsupported_and_cli_conflict() {
    // 1) FixedMulti (U1392, supply=2, req=2, ssh=2) under even_cap:
    //    Craft 0 fails WITHOUT spending charges -> Craft 1 has only 1 supply craft left -> even_cap releases ALL 2 charges!
    let py_fail_first = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m4-u1392", "solver_name": "M4 U1392",
            "mode": "step", "device": "cpu",
            "supported_actions": ["Observe", "Veneration", "WasteNot2", "MasterMend", "Groundwork"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        if ep.endswith("#c0"):
            act = "Observe"  # hits max_steps=2 -> fails without spending charges
        else:
            st = msg["state"]
            b = st["buffs"]
            legal = msg["legal_actions"]
            if st["durability"] <= 15 and "MasterMend" in legal:
                act = "MasterMend"
            elif b["waste_not"] == 0 and "WasteNot2" in legal:
                act = "WasteNot2"
            elif b["veneration"] == 0 and "Veneration" in legal:
                act = "Veneration"
            else:
                act = "Groundwork"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    let mut cfg = base_mission_cfg(py_cmd(py_fail_first), "m4-u1392");
    cfg.only_missions = Some(vec!["U1392".to_string()]);
    cfg.episodes_mission = 1;
    cfg.max_steps = 2;
    cfg.mission_policy = MissionPolicy::EvenCap;
    let rep = run_mission_benchmark(&cfg).expect("M4 fixed_multi test failed");
    let ep = &rep.per_mission[0].episodes[0];
    assert_eq!(ep.crafts.len(), 2);
    assert_eq!(ep.crafts[0].duty_charges_allocated, 1);
    assert_eq!(ep.crafts[0].duty_charges_spent, 0);
    assert_eq!(
        ep.crafts[1].duty_charges_allocated, 2,
        "FixedMulti even_cap must constrain remaining_crafts_est by supply_crafts_left=1 and release all 2 charges"
    );
    assert_eq!(rep.per_mission[0].per_recipe_stats.len(), 1);
    assert_eq!(rep.per_mission[0].per_recipe_stats[0].recipe_id, 37984);
    assert_eq!(rep.per_mission[0].per_recipe_stats[0].attempts, 2);

    // 2) Native mode: episode_start returning supported=false MUST still send mission_end("unsupported")
    let unsup_trace = unique_temp_path("m4_native_unsup", "json");
    let py_unsup = format!(
        r#"
import json, sys
events = []
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "m4-unsup", "solver_name": "M4 Unsup",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"],
            "version": "2.0", "capabilities": {{"mission_context": True, "time_budget_aware": False}}
        }}), flush=True)
    elif op == "mission_start":
        events.append("mission_start")
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "episode_start":
        events.append("episode_start_unsupported")
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": False, "reason": "no_recipe"}}), flush=True)
    elif op == "mission_end":
        events.append("mission_end:" + msg["outcome"])
        with open({trace:?}, "w") as f:
            json.dump(events, f)
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"#,
        trace = unsup_trace.to_string_lossy()
    );
    let mut cfg_u = base_mission_cfg(py_cmd(&py_unsup), "m4-unsup");
    cfg_u.only_missions = Some(vec!["U1392".to_string()]);
    cfg_u.episodes_mission = 1;
    cfg_u.mission_policy = MissionPolicy::Auto;
    let rep_u = run_mission_benchmark(&cfg_u).expect("M4 native unsupported failed");
    assert!(!rep_u.per_mission[0].supported);
    let events: Vec<String> =
        serde_json::from_str(&fs::read_to_string(&unsup_trace).unwrap()).unwrap();
    let _ = fs::remove_file(&unsup_trace);
    assert_eq!(
        events,
        vec!["mission_start", "episode_start_unsupported", "mission_end:unsupported"]
    );

    // 3) CLI conflict: --mode mission + --duty-charge-cap must fail fast with explicit error
    let bin = env!("CARGO_BIN_EXE_bench-runner");
    let out = std::process::Command::new(bin)
        .args([
            "--mode",
            "mission",
            "--mission-dataset",
            mission_dataset_path().to_str().unwrap(),
            "--duty-charge-cap",
            "1",
            "--solver-cmd",
            "true",
            "--solver-id",
            "x",
            "--solver-label",
            "x",
            "--out",
            unique_temp_path("cli_conflict", "json").to_str().unwrap(),
        ])
        .output()
        .expect("failed to execute bench-runner binary");
    assert!(!out.status.success(), "CLI must reject --mode mission with --duty-charge-cap");
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        stderr.contains("--duty-charge-cap"),
        "expected clear conflict message mentioning --duty-charge-cap, got: {stderr}"
    );

    // 3b) CLI accepts snake_case --timing-model standard_live/ideal_gcd and --mission-policy even_cap/zero_duty
    let cli_ok_out = unique_temp_path("cli_snake_ok", "json");
    let py_cli = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "cli-ok", "solver_name": "CLI OK",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "actions": ["BasicSynthesis"]}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let ok_run = std::process::Command::new(bin)
        .args([
            "--mode",
            "mission",
            "--mission-dataset",
            mission_dataset_path().to_str().unwrap(),
            "--profile",
            "era_bis_bare",
            "--timing-model",
            "standard_live",
            "--mission-policy",
            "even_cap",
            "--episodes-mission",
            "1",
            "--only-missions",
            "U1392",
            "--solver-cmd",
            &py_cmd(py_cli),
            "--solver-id",
            "cli-ok",
            "--solver-label",
            "CLI OK",
            "--out",
            cli_ok_out.to_str().unwrap(),
        ])
        .output()
        .expect("failed to execute bench-runner snake_case CLI test");
    assert!(
        ok_run.status.success(),
        "CLI must accept snake_case timing-model/mission-policy; stderr: {}",
        String::from_utf8_lossy(&ok_run.stderr)
    );
    let _ = fs::remove_file(&cli_ok_out);

    // 4) Final craft completed before episode_end RPC fails -> preserve MissionOutcome::Completed & respawn on next ep
    let py_bad_end = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m4-bad-end", "solver_name": "M4 Bad End",
            "mode": "step", "device": "cpu",
            "supported_actions": ["Veneration", "WasteNot2", "MasterMend", "Groundwork"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        st = msg["state"]
        b = st["buffs"]
        legal = msg["legal_actions"]
        if st["durability"] <= 15 and "MasterMend" in legal:
            act = "MasterMend"
        elif b["waste_not"] == 0 and "WasteNot2" in legal:
            act = "WasteNot2"
        elif b["veneration"] == 0 and "Veneration" in legal:
            act = "Veneration"
        else:
            act = "Groundwork"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        if msg["episode_id"].endswith("#c1"):
            # Fail episode_end on final craft after deliverables are already satisfied
            print(json.dumps({"req_id": msg["req_id"], "ok": False, "error": "boom"}), flush=True)
        else:
            print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    let mut cfg_end = base_mission_cfg(py_cmd(py_bad_end), "m4-bad-end");
    cfg_end.only_missions = Some(vec!["U1392".to_string()]);
    cfg_end.episodes_mission = 2;
    cfg_end.mission_policy = MissionPolicy::ZeroDuty;
    let rep_end = run_mission_benchmark(&cfg_end).expect("M4 bad episode_end failed");
    assert_eq!(rep_end.per_mission[0].mission_completion_rate, 1.0);
    for ep_e in &rep_end.per_mission[0].episodes {
        assert_eq!(ep_e.outcome, MissionOutcome::Completed);
        assert!(ep_e.mission_completed);
        assert_eq!(ep_e.deliverables_completed, 2);
    }
}

#[test]
fn test_scoring_cn755_exact_collectability_tiers_hq_and_reqq() {
    let rule = ScoringRule::OfficialCn755V1;
    let refin_50_60_85 = Some([50, 60, 85]);

    // Unsigned integer truncation: (24700 * [50,60,85]) / 1000 = [1235, 1482, 2099]
    assert_eq!(compute_collectability_tiers(24700, [50, 60, 85]), [1235, 1482, 2099]);

    // Exact CN 7.55 disassembly verification vectors
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 20990, 24700, 0, refin_50_60_85, false), 700);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 21875, 24700, 0, refin_50_60_85, false), 760);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 22871, 24700, 0, refin_50_60_85, false), 840);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 24700, 24700, 0, refin_50_60_85, false), 1000);

    // Tier boundaries: < low -> 0, [low, mid) -> 100, [mid, high) -> 300
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 12349, 24700, 0, refin_50_60_85, false), 0);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 12350, 24700, 0, refin_50_60_85, false), 100);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 14819, 24700, 0, refin_50_60_85, false), 100);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 14820, 24700, 0, refin_50_60_85, false), 300);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 20989, 24700, 0, refin_50_60_85, false), 300);

    // Alternative refin triples: [40, 55, 70] (+10 per 1%) and [60, 70, 90] (+30 per 1%)
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 7000, 10000, 0, Some([40, 55, 70]), false), 700);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 7100, 10000, 0, Some([40, 55, 70]), false), 710);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 8500, 10000, 0, Some([40, 55, 70]), false), 850);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 10000, 10000, 0, Some([40, 55, 70]), false), 1000);

    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 9000, 10000, 0, Some([60, 70, 90]), false), 700);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 9100, 10000, 0, Some([60, 70, 90]), false), 730);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 9500, 10000, 0, Some([60, 70, 90]), false), 850);
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, true, 10000, 10000, 0, Some([60, 70, 90]), false), 1000);

    // Normal HQ & Hard-threshold items
    assert_eq!(score_item(rule, ItemEvalKind::NormalHqFinal, true, 10000, 24000, 0, None, false), 200);
    assert_eq!(score_item(rule, ItemEvalKind::NormalHqFinal, true, 24000, 24000, 0, None, true), 800);
    assert_eq!(score_item(rule, ItemEvalKind::NormalHqIntermediate, true, 0, 10000, 0, None, false), 80);
    assert_eq!(score_item(rule, ItemEvalKind::NormalHqIntermediate, true, 10000, 10000, 0, None, true), 250);
    assert_eq!(score_item(rule, ItemEvalKind::ExpertReqQIntermediate, true, 21000, 21000, 21000, None, false), 80);
    assert_eq!(score_item(rule, ItemEvalKind::ExpertReqQIntermediate, true, 20999, 21000, 21000, None, false), 0);
    assert_eq!(score_item(rule, ItemEvalKind::ExpertReqQFinal, true, 33500, 33500, 33500, None, false), 1000);
    assert_eq!(score_item(rule, ItemEvalKind::ExpertReqQFinal, true, 33499, 33500, 33500, None, false), 0);

    // Incomplete craft always scores 0 regardless of quality
    assert_eq!(score_item(rule, ItemEvalKind::CollectableFinal, false, 24700, 24700, 0, refin_50_60_85, false), 0);
    assert_eq!(score_item(rule, ItemEvalKind::NormalHqFinal, false, 24000, 24000, 0, None, true), 0);
    assert_eq!(score_item(rule, ItemEvalKind::ExpertReqQFinal, false, 33500, 33500, 33500, None, false), 0);

    // Isolated HQ roll seed domain check
    let hq_s0 = derive_mission_hq_roll_seed(DEFAULT_ENV_SALT, 12345, "u31", 0, 0);
    let (env_s0, sol_s0) = derive_mission_attempt_seeds(DEFAULT_ENV_SALT, 12345, "u31", 0, 0);
    assert_eq!(MISSION_HQ_ROLL_SEED_DOMAIN, b"mission-hq-roll-v2:");
    assert_ne!(hq_s0, env_s0);
    assert_ne!(hq_s0, sol_s0);
}

#[test]
fn test_u1060_early_gold_stop_vs_spare_recovery_gold() {
    // Synthetic U1060 (bronze=400, silver=800, gold=1000, supply=2, refin=[50,60,85]):
    // Under era_bis_7_3 on r728 (control=5576, qDiv=180, qMod=100), base_quality = 344:
    //   - 2 BasicTouch = 344 + 378 = 722
    //   - 1 BasicTouch + 1 StandardTouch = 344 + 473 = 817
    //   - 3 BasicTouch = 344 + 378 + 412 = 1134
    //   - 4 BasicTouch = 1581 (capped at 1330)
    // With max_quality = 1330 (refin [50,60,85] -> tiers [66, 79, 113]):
    //   - 2 BasicTouch (722, c=72) -> 100 pts
    //   - BasicTouch + StandardTouch (817, c=81) -> 300 pts
    //   - 3 BasicTouch (1134, c=113, pct_int=85) -> 700 pts
    //   - 4 BasicTouch (1330, 100%) -> 1000 pts
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut u1060 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1060)
        .unwrap()
        .clone();
    u1060["id"] = json!("synth_u1060_scoring");
    u1060["recipes"][0]["max_progress"] = json!(100);
    u1060["recipes"][0]["difficulty"] = json!(100);
    u1060["recipes"][0]["max_quality"] = json!(1330);
    u1060["recipes"][0]["target_quality"] = json!(1330);
    ds["missions"] = json!([u1060]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("u1060_scoring", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    // Case A: Craft 0 gets 100% (4 BasicTouch -> 1190 -> 1000 pts) -> early Gold stop after 1 craft!
    let py_early = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "u1060-early", "solver_name": "U1060 Early",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        act = "BasicTouch" if msg["state"]["quality"] < 1330 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py_early), "u1060-early");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 2;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    cfg.condition_model_override = Some("deterministic_normal".to_string());
    let rep_a = run_mission_benchmark(&cfg).expect("U1060 early gold failed");
    let ma = &rep_a.per_mission[0];
    assert_eq!(ma.gold_rate, 1.0);
    assert_eq!(ma.first_round_gold_rate, 1.0);
    assert_eq!(ma.spare_recovery_gold_rate, 0.0);
    assert_eq!(ma.attempted_crafts_mean, 1.0, "1000-pt first craft must stop immediately with Gold");
    assert_eq!(ma.supply_consumed_mean, 1.0);
    assert_eq!(ma.mean_mission_score, 1000.0);
    assert_eq!(ma.episodes[0].rank, Some(MissionRank::Gold));
    assert_eq!(ma.episodes[0].crafts.len(), 1);
    assert_eq!(ma.episodes[0].crafts[0].base_item_score, 1000);
    assert_eq!(ma.episodes[0].crafts[0].awarded_score, 1000);

    // Case B: Craft 0 gets 700 pts (3 BasicTouch = 1018/1190 -> c=101, 85% -> 700 pts),
    // triggers Craft 1 which gets 300 pts (BasicTouch + StandardTouch = 733/1190 -> c=73 -> 300 pts) -> 1000 pts Gold via spare recovery!
    let py_spare = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "u1060-spare", "solver_name": "U1060 Spare",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "StandardTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        st = msg["state"]
        if ep.endswith("#c0"):
            act = "BasicTouch" if st["step"] <= 3 else "BasicSynthesis"
        else:
            if st["step"] == 1:
                act = "BasicTouch"
            elif st["step"] == 2:
                act = "StandardTouch"
            else:
                act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    cfg.solver_cmd = py_cmd(py_spare);
    cfg.solver_id = "u1060-spare".to_string();
    let rep_b = run_mission_benchmark(&cfg).expect("U1060 spare recovery failed");
    let mb = &rep_b.per_mission[0];
    assert_eq!(mb.gold_rate, 1.0);
    assert_eq!(mb.first_round_gold_rate, 0.0);
    assert_eq!(mb.spare_recovery_gold_rate, 1.0);
    assert_eq!(mb.attempted_crafts_mean, 2.0);
    assert_eq!(mb.supply_consumed_mean, 2.0);
    assert_eq!(mb.mean_mission_score, 1000.0);
    assert_eq!(mb.episodes[0].rank, Some(MissionRank::Gold));
    assert_eq!(mb.episodes[0].crafts[0].base_item_score, 700);
    assert_eq!(mb.episodes[0].crafts[1].base_item_score, 300);

    // Case C: Craft 0 gets 700 pts + Craft 1 gets 100 pts (2 BasicTouch = 648/1190 -> c=64 -> 100 pts) -> 800 pts Silver!
    let py_silver = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "u1060-silver", "solver_name": "U1060 Silver",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        st = msg["state"]
        limit = 3 if ep.endswith("#c0") else 2
        act = "BasicTouch" if st["step"] <= limit else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    cfg.solver_cmd = py_cmd(py_silver);
    cfg.solver_id = "u1060-silver".to_string();
    let rep_c = run_mission_benchmark(&cfg).expect("U1060 silver failed");
    let _ = fs::remove_file(&tmp_ds);
    let mc = &rep_c.per_mission[0];
    assert_eq!(mc.gold_rate, 0.0);
    assert_eq!(mc.silver_or_better_rate, 1.0);
    assert_eq!(mc.bronze_or_better_rate, 1.0);
    assert_eq!(mc.mission_fail_rate, 0.0);
    assert_eq!(mc.mean_mission_score, 800.0);
    assert_eq!(mc.episodes[0].rank, Some(MissionRank::Silver));
}

#[test]
fn test_u1065_and_u31_spare_recovery_round2_gold() {
    // Build synthetic U1065 (collectable final, supply=2, gold=1080) and U31 (normal_hq_final, supply=2, gold=880):
    // - U1065: Round 1 Inter (+80) + Final 700 pts (total 780 < 1080) -> automatically runs Round 2 Inter (+80) + Final 300 pts -> total 1160 Gold!
    // - U31: Round 1 Inter (+80) + Final 0 quality (1% HQ -> NQ +200 -> 280 < 880) -> automatically runs Round 2 Inter (+80) + Final 100% quality (HQ +800) -> total 1160 Gold!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut u1065 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1065)
        .unwrap()
        .clone();
    u1065["id"] = json!("synth_u1065_spare_gold");
    u1065["recipes"][0]["max_progress"] = json!(100);
    u1065["recipes"][0]["difficulty"] = json!(100);
    u1065["recipes"][0]["max_quality"] = json!(100);
    u1065["recipes"][0]["required_quality"] = json!(100);
    u1065["recipes"][0]["min_quality"] = json!(100);
    u1065["recipes"][0]["target_quality"] = json!(100);
    u1065["recipes"][1]["max_progress"] = json!(100);
    u1065["recipes"][1]["difficulty"] = json!(100);
    u1065["recipes"][1]["max_quality"] = json!(1330);
    u1065["recipes"][1]["target_quality"] = json!(1330);

    let mut u31 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 31)
        .unwrap()
        .clone();
    u31["id"] = json!("synth_u31_spare_gold");
    u31["recipes"][0]["max_progress"] = json!(100);
    u31["recipes"][0]["difficulty"] = json!(100);
    u31["recipes"][0]["max_quality"] = json!(100);
    u31["recipes"][0]["required_quality"] = json!(100);
    u31["recipes"][0]["min_quality"] = json!(100);
    u31["recipes"][0]["target_quality"] = json!(100);
    u31["recipes"][1]["max_progress"] = json!(100);
    u31["recipes"][1]["difficulty"] = json!(100);
    u31["recipes"][1]["max_quality"] = json!(100);
    u31["recipes"][1]["target_quality"] = json!(100);

    ds["missions"] = json!([u1065, u31]);
    ds["mission_count"] = json!(2);
    let tmp_ds = unique_temp_path("chain_spare_gold", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "chain-spare", "solver_name": "Chain Spare",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "StandardTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        st = msg["state"]
        if "u1065" in ep:
            if ep.endswith("#c0") or ep.endswith("#c2"):
                act = "BasicTouch" if st["quality"] < 100 else "BasicSynthesis"
            elif ep.endswith("#c1"):
                act = "BasicTouch" if st["step"] <= 3 else "BasicSynthesis"  # 1018/1190 -> 700 pts
            else:
                if st["step"] == 1:
                    act = "BasicTouch"
                elif st["step"] == 2:
                    act = "StandardTouch"  # 733/1190 -> 300 pts
                else:
                    act = "BasicSynthesis"
        else:
            # U31: #c0 inter 100%, #c1 final 0 quality (1% HQ -> NQ +200), #c2 inter 100%, #c3 final 100% (HQ +800)
            if ep.endswith("#c1"):
                act = "BasicSynthesis"
            else:
                act = "BasicTouch" if st["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;

    let mut cfg = base_mission_cfg(py_cmd(py), "chain-spare");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    cfg.condition_model_override = Some("deterministic_normal".to_string());
    let rep = run_mission_benchmark(&cfg).expect("chain spare gold failed");
    let _ = fs::remove_file(&tmp_ds);

    // U1065 verification: 80 + 700 + 80 + 300 = 1160 >= 1080 -> Gold via Round 2!
    let m1065 = &rep.per_mission[0];
    assert_eq!(m1065.gold_rate, 1.0);
    assert_eq!(m1065.first_round_gold_rate, 0.0);
    assert_eq!(m1065.spare_recovery_gold_rate, 1.0);
    assert_eq!(m1065.mean_mission_score, 1160.0);
    let ep1065 = &m1065.episodes[0];
    assert_eq!(ep1065.rank, Some(MissionRank::Gold));
    assert_eq!(ep1065.crafts.len(), 4);
    assert_eq!(ep1065.crafts[0].base_item_score, 80);
    assert_eq!(ep1065.crafts[1].base_item_score, 700);
    assert_eq!(ep1065.crafts[2].base_item_score, 80);
    assert_eq!(ep1065.crafts[3].base_item_score, 300);

    // U31 verification: 80 + 200 (NQ) + 80 + 800 (HQ) = 1160 >= 880 -> Gold via Round 2!
    let m31 = &rep.per_mission[1];
    let ep31 = &m31.episodes[0];
    assert_eq!(ep31.rank, Some(MissionRank::Gold));
    assert_eq!(ep31.crafts.len(), 4);
    assert!((ep31.crafts[1].hq_prob - 0.01).abs() < 1e-9);
    assert!(!ep31.crafts[1].hq_rolled);
    assert_eq!(ep31.crafts[1].base_item_score, 200);
    assert!((ep31.crafts[3].hq_prob - 1.0).abs() < 1e-9);
    assert!(ep31.crafts[3].hq_rolled);
    assert_eq!(ep31.crafts[3].base_item_score, 800);
    assert_eq!(ep31.mission_score, 1160);
    assert!(ep31.spare_recovery_gold);
}

#[test]
fn test_u1396_three_stage_recovery_unclamped_charges_and_multiplier() {
    // U1396 (initial 240s, 4 SSH):
    //   Stage 0: th=1000, 100%, +180s, +2 SSH
    //   Stage 1: th=2500, 150%, +360s, +6 SSH
    //   Stage 2: th=None, 200%, +0s,   +0 SSH
    // Scaled-down progress/quality (100/100) so:
    // - Craft 0 (Stage 0, 100%): finishes 100% without spending SSH -> awarded 1000 -> advances to Stage 1 (+180s=420s, pool 4+2=6 > 4!)
    // - Craft 1 (Stage 1, 150%): finishes 100% without spending SSH -> awarded 1500 (score 2500) -> advances to Stage 2 (+360s=780s, pool 6+6=12 > 4!)
    // - Craft 2 (Stage 2, 200%): spends 6 SSH IN ONE CRAFT (proving charges > 4 are 100% legal after refund!) and finishes 100% -> awarded 2000 (score 4500)!
    // Also verify native MissionContext receives live mission_score, current_stage, current_multiplier_pct, next_stage_threshold, and unclamped remaining_duty_charges!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["id"] = json!("synth_u1396_3stage");
    // Limit supply to 4 so episode finishes cleanly after 4 crafts (still verifying full 240->420->780s & 4->6->12 SSH unlocks)
    u1396["supply_items"][0]["initial_qty"] = json!(4);
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([u1396]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("u1396_3stage", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let ctx_log = unique_temp_path("u1396_ctx", "json");
    let py = format!(
        r##"
import json, sys
seen = []
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "u1396-v2", "solver_name": "U1396 V2",
            "mode": "step", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "BasicTouch", "BasicSynthesis"],
            "version": "2.0",
            "capabilities": {{"mission_context": True, "time_budget_aware": True}}
        }}), flush=True)
    elif op == "mission_start":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "episode_start":
        ctx = msg["mission_context"]
        seen.append({{
            "craft_idx": ctx["craft_attempt_idx"],
            "remaining_duty_charges": ctx["remaining_duty_charges"],
            "total_duty_charges": ctx["total_duty_charges"],
            "time_limit_sec": ctx["time_limit_sec"],
            "mission_score": ctx["mission_score"],
            "current_stage": ctx["current_stage"],
            "current_multiplier_pct": ctx["current_multiplier_pct"],
            "next_stage_threshold": ctx.get("next_stage_threshold"),
            "allocated_in_case": msg["case"]["recipe"]["stellar_steady_hand_charges"],
        }})
        with open({log:?}, "w") as f:
            json.dump(seen, f)
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        st = msg["state"]
        # On craft #c2 (after Stage 2 unlocked 12 SSH), cast StellarSteadyHand 6 times in one craft!
        if ep.endswith("#c2") and st["step"] <= 6:
            act = "StellarSteadyHand"
        elif st["quality"] < 100:
            act = "BasicTouch"
        else:
            act = "BasicSynthesis"
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "action": act}}), flush=True)
    elif op == "episode_end":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "mission_end":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"##,
        log = ctx_log.to_string_lossy()
    );

    let mut cfg = base_mission_cfg(py_cmd(&py), "u1396-v2");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.mission_policy = MissionPolicy::Auto;
    cfg.condition_model_override = Some("deterministic_normal".to_string());
    let rep = run_mission_benchmark(&cfg).expect("U1396 3-stage test failed");
    let _ = fs::remove_file(&tmp_ds);

    let m = &rep.per_mission[0];
    assert_eq!(m.illegal_count, 0);
    assert_eq!(m.stage1_clear_rate, 1.0);
    assert_eq!(m.stage2_clear_rate, 1.0);
    assert_eq!(m.mean_total_time_unlocked_sec, 780.0);
    assert_eq!(m.mean_total_charges_unlocked, 12.0);
    // 1000 (1.0x) + 1500 (1.5x) + 2000 (2.0x) + 2000 (2.0x) = 6500
    assert_eq!(m.mean_mission_score, 6500.0);
    let ep = &m.episodes[0];
    assert_eq!(ep.rank, None);
    assert_eq!(ep.stage_reached, 2);
    assert_eq!(ep.duty_charges_spent, 6);
    assert_eq!(ep.duty_charges_wasted, 6);
    assert_eq!(ep.crafts[0].stage_advanced_to, Some(1));
    assert_eq!(ep.crafts[0].time_refunded_sec, 180);
    assert_eq!(ep.crafts[0].charges_refunded, 2);
    assert_eq!(ep.crafts[1].multiplier_pct, 150);
    assert_eq!(ep.crafts[1].awarded_score, 1500);
    assert_eq!(ep.crafts[1].stage_advanced_to, Some(2));
    assert_eq!(ep.crafts[1].time_refunded_sec, 360);
    assert_eq!(ep.crafts[1].charges_refunded, 6);
    assert_eq!(ep.crafts[2].multiplier_pct, 200);
    assert_eq!(ep.crafts[2].awarded_score, 2000);
    assert_eq!(ep.crafts[2].duty_charges_allocated, 12);
    assert_eq!(ep.crafts[2].duty_charges_spent, 6);

    let seen: Value = serde_json::from_str(&fs::read_to_string(&ctx_log).unwrap()).unwrap();
    let _ = fs::remove_file(&ctx_log);
    assert_eq!(seen[0]["remaining_duty_charges"], 4);
    assert_eq!(seen[0]["time_limit_sec"], 240);
    assert_eq!(seen[0]["current_stage"], 0);
    assert_eq!(seen[0]["current_multiplier_pct"], 100);
    assert_eq!(seen[0]["next_stage_threshold"], 1000);
    assert_eq!(seen[1]["remaining_duty_charges"], 6);
    assert_eq!(seen[1]["time_limit_sec"], 420);
    assert_eq!(seen[1]["current_stage"], 1);
    assert_eq!(seen[1]["current_multiplier_pct"], 150);
    assert_eq!(seen[1]["next_stage_threshold"], 2500);
    assert_eq!(seen[2]["remaining_duty_charges"], 12);
    assert_eq!(seen[2]["allocated_in_case"], 12);
    assert_eq!(seen[2]["time_limit_sec"], 780);
    assert_eq!(seen[2]["current_stage"], 2);
    assert_eq!(seen[2]["current_multiplier_pct"], 200);
    assert!(seen[2]["next_stage_threshold"].is_null());
}

#[test]
fn test_u1396_shadow_clock_blocks_stage_recovery_for_slow_solver() {
    // Slow solver sleeps 0.60s per step on a 1s initial-time 3-stage mission:
    // - Primary clock finishes Craft 0 at 0.15s <= 1.0s, unlocks Stage 1 (+10s, 1.5x) & Stage 2 (+20s, 2.0x),
    //   finishing all 3 supplied crafts for 4500 primary points.
    // - Shadow clock has Craft 0 finishing at > 1.0s (2 * 0.60s overrun), so Stage 1 is NEVER unlocked on shadow clock ->
    //   realtime_adjusted_mission_score == 0 and realtime_adjusted_completed_crafts == 0!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    ds["timing_models"]["standard_live"] = json!({
        "buff_sec": 0.05,
        "action_sec": 0.05,
        "craft_overhead_sec": 0.05
    });
    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["id"] = json!("synth_u1396_shadow_stage_gate");
    u1396["time_limit_sec"] = json!(1);
    u1396["supply_items"][0]["initial_qty"] = json!(3);
    u1396["stages"][0]["recover_time_sec"] = json!(10);
    u1396["stages"][1]["recover_time_sec"] = json!(20);
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([u1396]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("u1396_shadow_stage", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "slow-stage", "solver_name": "Slow Stage",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        time.sleep(0.55)
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py), "slow-stage");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.budget_ms = 800;
    cfg.step_timeout_grace_ms = 1000;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    cfg.condition_model_override = Some("deterministic_normal".to_string());

    let rep = run_mission_benchmark(&cfg).expect("U1396 shadow stage test failed");
    let _ = fs::remove_file(&tmp_ds);

    let m = &rep.per_mission[0];
    assert_eq!(m.mean_mission_score, 4500.0);
    assert_eq!(m.stage1_clear_rate, 1.0);
    assert_eq!(m.stage2_clear_rate, 1.0);
    assert_eq!(
        m.realtime_adjusted_mission_score_mean, 0.0,
        "shadow clock missed initial 1.0s deadline on Craft 0 so it must NOT unlock Stage 1/2 time or score"
    );
    assert_eq!(m.realtime_adjusted_completed_crafts_mean, 0.0);
}

#[test]
fn test_illegal_action_diagnostics_wrong_duty_type_and_overdraft() {
    // 1) Wrong duty action type: emitting MaterialMiracle on U1067 (StellarSteadyHand mission)
    let py_wrong = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "bad-duty", "solver_name": "Bad Duty",
            "mode": "step", "device": "cpu", "supported_actions": ["MaterialMiracle"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "MaterialMiracle"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg = base_mission_cfg(py_cmd(py_wrong), "bad-duty");
    cfg.only_missions = Some(vec!["U1067".to_string()]);
    cfg.episodes_mission = 1;
    cfg.mission_policy = MissionPolicy::Passthrough;
    let rep_w = run_mission_benchmark(&cfg).expect("wrong duty test failed");
    let mw = &rep_w.per_mission[0];
    assert_eq!(mw.illegal_count, 1);
    assert_eq!(mw.illegal_events.len(), 1);
    assert_eq!(mw.illegal_events[0].attempted_action, "MaterialMiracle");
    assert_eq!(mw.illegal_events[0].reason, "wrong_duty_action_type");

    // 2) Overdraft: U1067 has 1 SSH charge; emitting StellarSteadyHand twice triggers duty_charges_exhausted on step 2
    let py_overdraft = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "overdraft", "solver_name": "Overdraft",
            "mode": "step", "device": "cpu", "supported_actions": ["StellarSteadyHand"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "StellarSteadyHand"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    cfg.solver_cmd = py_cmd(py_overdraft);
    cfg.solver_id = "overdraft".to_string();
    let rep_o = run_mission_benchmark(&cfg).expect("overdraft test failed");
    let mo = &rep_o.per_mission[0];
    assert_eq!(mo.illegal_count, 1);
    assert_eq!(mo.illegal_events.len(), 1);
    assert_eq!(mo.illegal_events[0].step, 2);
    assert_eq!(mo.illegal_events[0].attempted_action, "StellarSteadyHand");
    assert_eq!(mo.illegal_events[0].reason, "duty_charges_exhausted");

    // 3) Macro mode skipping excess duty actions records macro_skipped_duty_actions_mean
    let py_macro_skip = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "macro-skip", "solver_name": "Macro Skip",
            "mode": "macro", "device": "cpu", "supported_actions": ["StellarSteadyHand", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        # Emit 3 StellarSteadyHand when only 1 is allocated -> 2 skipped duty actions per craft!
        acts = ["StellarSteadyHand", "StellarSteadyHand", "StellarSteadyHand", "BasicSynthesis"]
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "actions": acts}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_m = base_mission_cfg(py_cmd(py_macro_skip), "macro-skip");
    cfg_m.only_missions = Some(vec!["U1392".to_string()]);
    cfg_m.episodes_mission = 1;
    cfg_m.mission_policy = MissionPolicy::EvenCap;
    let rep_m = run_mission_benchmark(&cfg_m).expect("macro skip test failed");
    let mm = &rep_m.per_mission[0];
    assert_eq!(mm.illegal_count, 0);
    assert!(mm.macro_skipped_duty_actions_mean >= 1.5);
    assert_eq!(mm.episodes[0].crafts[0].macro_skipped_duty_actions, 2);
}

#[test]
fn test_raw_craft_traces_offline_score_recomputation_exact_parity() {
    // Run real dataset missions U31, U1065, U1396 (scaled down to fast progress/quality for instant test),
    // serialize full report to JSON, and independently recompute every craft's base_item_score,
    // awarded_score, and episode mission_score purely from the JSON craft traces -> 100% exact parity!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut selected = Vec::new();
    for mid in [31, 1065, 1396] {
        let mut m = ds["missions"]
            .as_array()
            .unwrap()
            .iter()
            .find(|x| x["mission_id"] == mid)
            .unwrap()
            .clone();
        if mid == 1396 {
            m["supply_items"][0]["initial_qty"] = json!(4);
        }
        for r in m["recipes"].as_array_mut().unwrap() {
            r["max_progress"] = json!(100);
            r["difficulty"] = json!(100);
            r["max_quality"] = json!(100);
            r["target_quality"] = json!(100);
            if r["required_quality"].as_u64().unwrap_or(0) > 0 {
                r["required_quality"] = json!(100);
                r["min_quality"] = json!(100);
            }
        }
        selected.push(m);
    }
    ds["missions"] = Value::Array(selected);
    ds["mission_count"] = json!(3);
    let tmp_ds = unique_temp_path("trace_parity", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "parity", "solver_name": "Parity",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py), "parity");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 2;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    let rep = run_mission_benchmark(&cfg).expect("trace parity benchmark failed");
    let loaded_ds = MissionDatasetFile::load(&tmp_ds).unwrap();
    let _ = fs::remove_file(&tmp_ds);

    // Round-trip through JSON to guarantee every required trace field is serialized cleanly
    let json_text = serde_json::to_string(&rep).unwrap();
    let rep_back: bench_runner::mission::MissionBenchmarkReport =
        serde_json::from_str(&json_text).unwrap();

    for mr in &rep_back.per_mission {
        let m_entry = loaded_ds
            .missions
            .iter()
            .find(|m| m.mission_id == mr.mission_id)
            .unwrap();
        for ep in &mr.episodes {
            let mut recomputed_mission_score: u32 = 0;
            for c in &ep.crafts {
                assert_eq!(c.buff_actions + c.action_steps, c.steps);
                let r_entry = m_entry
                    .recipes
                    .iter()
                    .find(|r| r.recipe_id == c.recipe_id)
                    .unwrap();
                let recomputed_base = score_item(
                    mr.scoring_rule,
                    r_entry.item_eval_kind.unwrap(),
                    c.in_game_completed,
                    c.final_quality,
                    c.max_quality,
                    r_entry.required_quality,
                    r_entry.refin_thresholds,
                    c.hq_rolled,
                );
                assert_eq!(recomputed_base, c.base_item_score);
                let recomputed_awarded = recomputed_base * c.multiplier_pct / 100;
                assert_eq!(recomputed_awarded, c.awarded_score);
                recomputed_mission_score += recomputed_awarded;
            }
            assert_eq!(recomputed_mission_score, ep.mission_score);
        }
    }
}

#[test]
fn test_h1_collectable_grade_thresholds_aligned_to_exd_refin() {
    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    let opts = MissionResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Dataset,
        timing_model: TimingModelKind::StandardLive,
    };

    let mut checked_collectables = 0usize;
    for m in &ds.missions {
        let res = ds.resolve_mission(m, &opts).unwrap();
        for r in &res.recipes {
            if r.item_eval_kind == ItemEvalKind::CollectableFinal {
                checked_collectables += 1;
                let refin = r.refin_thresholds.expect("collectable must have refin_thresholds");
                let tiers = compute_collectability_tiers(r.recipe_spec.max_quality, refin);
                let expected = [tiers[0] * 10, tiers[2] * 10, r.recipe_spec.max_quality];
                assert_eq!(r.recipe_spec.min_quality, 0, "collectable min_quality must stay 0");
                assert_eq!(r.protocol_case.recipe.min_quality, 0);
                assert_eq!(r.recipe_spec.target_quality, r.recipe_spec.max_quality);
                assert_eq!(r.recipe_spec.grade_thresholds, expected);
                assert_eq!(r.protocol_case.recipe.grade_thresholds, expected);
                if r.recipe_spec.recipe_id == 37527 {
                    assert_eq!(expected, [13950, 23710, 27900]);
                }
            }
        }
    }
    assert_eq!(checked_collectables, 7);
}

#[test]
fn test_h2_macro_timeout_prevents_u1396_spin_while_allowing_changed_alloc() {
    // Part A: U1396 (supply=999, 240s->780s) under passthrough:
    // Macro succeeds when ssh <= 4 (spending all allocated charges via StellarSteadyHand + BasicTouch + BasicSynthesis),
    // then times out when Stage 2 unlocks alloc=6!
    // Must stop immediately after 1 timeout craft (attempted_crafts == 3, NOT 100+!).
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["id"] = json!("h2_u1396_no_spin");
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([u1396]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("h2_u1396_nospin", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py_spin = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h2-u1396", "solver_name": "H2 U1396",
            "mode": "macro", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        ssh = msg["case"]["recipe"]["stellar_steady_hand_charges"]
        if ssh >= 6:
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": [], "reason": "timeout", "timed_out": True, "truncated": True
            }), flush=True)
        else:
            acts = ["StellarSteadyHand"] * ssh + ["BasicTouch", "BasicSynthesis"]
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True, "actions": acts
            }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py_spin), "h2-u1396");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 2;
    cfg.mission_policy = MissionPolicy::Passthrough;
    cfg.condition_model_override = Some("deterministic_normal".to_string());
    let rep = run_mission_benchmark(&cfg).expect("H2 U1396 no-spin test failed");
    let _ = fs::remove_file(&tmp_ds);

    let m = &rep.per_mission[0];
    assert_eq!(m.stage1_clear_rate, 1.0);
    assert_eq!(m.stage2_clear_rate, 1.0);
    assert_eq!(m.mean_mission_score, 2500.0);
    assert_eq!(m.attempted_crafts_mean, 3.0, "must stop immediately after 1 timeout on ssh=6, not spin 98 times");
    assert_eq!(m.timeout_count, 2, "exactly 1 timeout per episode across 2 episodes");
    assert_eq!(m.macro_cache_misses, 3);
    assert_eq!(m.macro_cache_hits, 2);

    // Part B: U1392 (supply=2) under even_cap: Craft 0 (alloc=1) times out -> Craft 1 gets alloc=2 (changed key!) -> succeeds!
    let py_changed = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h2-u1392-chg", "solver_name": "H2 U1392 Changed",
            "mode": "macro", "device": "cpu",
            "supported_actions": ["Veneration", "WasteNot2", "MasterMend", "Groundwork"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        ssh = msg["case"]["recipe"]["stellar_steady_hand_charges"]
        if ssh == 1:
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": [], "reason": "timeout", "timed_out": True, "truncated": True
            }), flush=True)
        else:
            acts = ["Veneration", "WasteNot2", "Groundwork", "Groundwork", "Groundwork", "Groundwork", "MasterMend", "Veneration", "Groundwork", "Groundwork"]
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "actions": acts}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_c = base_mission_cfg(py_cmd(py_changed), "h2-u1392-chg");
    cfg_c.only_missions = Some(vec!["U1392".to_string()]);
    cfg_c.episodes_mission = 1;
    cfg_c.mission_policy = MissionPolicy::EvenCap;
    let rep_c = run_mission_benchmark(&cfg_c).expect("H2 changed alloc test failed");
    let ep_c = &rep_c.per_mission[0].episodes[0];
    assert_eq!(ep_c.attempted_crafts, 2, "changed alloc (1 -> 2) must NOT be short-circuited");
    assert_eq!(ep_c.completed_crafts, 1);
}

#[test]
fn test_m1_summary_overall_no_cross_track_denominator_dilution() {
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut u1060 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1060)
        .unwrap()
        .clone();
    u1060["recipes"][0]["max_progress"] = json!(100);
    u1060["recipes"][0]["difficulty"] = json!(100);
    u1060["recipes"][0]["max_quality"] = json!(100);
    u1060["recipes"][0]["target_quality"] = json!(100);

    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["supply_items"][0]["initial_qty"] = json!(3);
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);

    ds["missions"] = json!([u1060, u1396]);
    ds["mission_count"] = json!(2);
    let tmp_ds = unique_temp_path("m1_summary_denom", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m1-denom", "solver_name": "M1 Denom",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = base_mission_cfg(py_cmd(py), "m1-denom");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    cfg.condition_model_override = Some("deterministic_normal".to_string());
    let rep = run_mission_benchmark(&cfg).expect("M1 summary denom test failed");
    let _ = fs::remove_file(&tmp_ds);

    // Overall summary must NOT dilute gold_rate (1 standard mission -> 1.0) or stage1/2 (1 timed mission -> 1.0)
    assert_eq!(rep.summary.overall.supported_count, 2);
    assert!((rep.summary.overall.mean_gold_rate - 1.0).abs() < 1e-12);
    assert!((rep.summary.overall.mean_silver_or_better_rate - 1.0).abs() < 1e-12);
    assert!((rep.summary.overall.mean_bronze_or_better_rate - 1.0).abs() < 1e-12);
    assert!((rep.summary.overall.mean_stage1_clear_rate - 1.0).abs() < 1e-12);
    assert!((rep.summary.overall.mean_stage2_clear_rate - 1.0).abs() < 1e-12);
    assert_eq!(rep.summary.by_category["timed_3stage"].mean_gold_rate, 0.0);
    assert_eq!(rep.summary.by_category["limited_multi"].mean_stage1_clear_rate, 0.0);
}

#[test]
fn test_m3_offline_recompute_realtime_adjusted_mission_score_from_crafts() {
    // Craft 0 is fast (finishes at 0.15s <= 1.0s on BOTH primary & shadow -> unlocks Stage 1 +1s, 1.5x);
    // Craft 1 sleeps 1.2s on step 1 -> finishes at 0.30s on primary (unlocks Stage 2 +2s, 2.0x)
    //   but shadow_elapsed > 2.0s (misses Stage 1 shadow limit 2.0s -> 0 shadow pts, stays Stage 1!);
    // Craft 2 is fast -> primary gets 2000 (total 4500), shadow still > 2.0s -> total shadow stays 1000!
    // Verify offline recomputation strictly from serialized crafts[] matches ep.realtime_adjusted_mission_score == 1000!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    ds["timing_models"]["standard_live"] = json!({
        "buff_sec": 0.05,
        "action_sec": 0.05,
        "craft_overhead_sec": 0.05
    });
    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["id"] = json!("m3_shadow_recompute");
    u1396["time_limit_sec"] = json!(1);
    u1396["supply_items"][0]["initial_qty"] = json!(3);
    u1396["stages"][0]["recover_time_sec"] = json!(1);
    u1396["stages"][1]["recover_time_sec"] = json!(2);
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([u1396]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("m3_shadow_recomp", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py = r##"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m3-shadow", "solver_name": "M3 Shadow",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        if msg["episode_id"].endswith("#c1") and msg["state"]["step"] == 1:
            time.sleep(1.9)
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;

    let mut cfg = base_mission_cfg(py_cmd(py), "m3-shadow");
    cfg.mission_dataset_path = tmp_ds.clone();
    cfg.episodes_mission = 1;
    cfg.budget_ms = 2500;
    cfg.step_timeout_grace_ms = 1000;
    cfg.mission_policy = MissionPolicy::ZeroDuty;
    cfg.condition_model_override = Some("deterministic_normal".to_string());
    let rep = run_mission_benchmark(&cfg).expect("M3 shadow recompute test failed");
    let loaded_ds = MissionDatasetFile::load(&tmp_ds).unwrap();
    let _ = fs::remove_file(&tmp_ds);

    assert_eq!(
        rep.meta.seed_domain_hq_roll.as_deref(),
        Some("mission-hq-roll-v2:")
    );
    let rep_back: bench_runner::mission::MissionBenchmarkReport =
        serde_json::from_str(&serde_json::to_string(&rep).unwrap()).unwrap();
    let m_entry = &loaded_ds.missions[0];
    let ep = &rep_back.per_mission[0].episodes[0];
    assert_eq!(ep.mission_score, 4500);
    assert_eq!(ep.realtime_adjusted_mission_score, 1000);

    // Offline recompute shadow score purely from crafts[] (mission_elapsed_sec_at_finish + gcd_overrun_sec_at_finish)
    let mut shadow_score = 0u32;
    let mut shadow_stage = 0usize;
    let mut shadow_limit_sec = f64::from(m_entry.time_limit_sec);
    for c in &ep.crafts {
        if !c.in_game_completed {
            continue;
        }
        let shadow_elapsed = c.mission_elapsed_sec_at_finish + c.gcd_overrun_sec_at_finish;
        if shadow_elapsed <= shadow_limit_sec + 1e-9 {
            let mult = m_entry.stages[shadow_stage].multiplier_pct;
            let base = score_item(
                rep_back.per_mission[0].scoring_rule,
                m_entry.recipes[0].item_eval_kind.unwrap(),
                true,
                c.final_quality,
                c.max_quality,
                m_entry.recipes[0].required_quality,
                m_entry.recipes[0].refin_thresholds,
                c.hq_rolled,
            );
            shadow_score += base * mult / 100;
            while let Some(st) = m_entry.stages.get(shadow_stage) {
                if let Some(th) = st.threshold
                    && shadow_score >= th
                {
                    shadow_limit_sec += f64::from(st.recover_time_sec);
                    shadow_stage += 1;
                    continue;
                }
                break;
            }
        }
    }
    assert_eq!(shadow_score, ep.realtime_adjusted_mission_score);
}

#[test]
fn test_cosmic_sweep_derivation_and_h1_grade_thresholds_parity() {
    use bench_runner::mission::{
        CosmicSweepConfig, MissionResolutionOptions, TimingModelKind, derive_sweep_cases,
        sweep_max_charges_for_mission,
    };

    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    for profile in ["current_lv100_175tool", "era_bis", "era_bis_bare"] {
        let opts = MissionResolutionOptions {
            profile: profile.to_string(),
            max_steps: 250,
            force_specialist: false,
            condition_model_override: None,
            orb_model_override: OrbModelOverride::Dataset,
            timing_model: TimingModelKind::StandardLive,
        };
        let planned = derive_sweep_cases(&ds, &opts, None, None).unwrap();
        // 4 chains (2 recipes * 2 caps = 16) + U582(2) + U1060(2) + U1392(3) + U1395(5) + U1396(7) + U1397(5) = 40
        assert_eq!(
            planned.len(),
            40,
            "expected exactly 40 (recipe, init_q, c) sweep cases for profile {profile}"
        );

        // Verify per-mission charge bounds & exact H1 grade_thresholds alignment with MissionSimEngine
        for m in &ds.missions {
            let expected_c_max = match m.mission_id {
                31 | 586 | 1065 | 1067 | 582 | 1060 => 1,
                1392 => 2,
                1395 | 1397 => 4,
                1396 => 6,
                other => panic!("unexpected mission_id {other}"),
            };
            assert_eq!(sweep_max_charges_for_mission(m), expected_c_max);

            let resolved = ds.resolve_mission(m, &opts).unwrap();
            for r in &resolved.recipes {
                let matching: Vec<_> = planned
                    .iter()
                    .filter(|p| p.recipe.recipe_spec.recipe_id == r.recipe_spec.recipe_id)
                    .collect();
                assert_eq!(matching.len(), usize::from(expected_c_max) + 1);
                for (idx, p) in matching.iter().enumerate() {
                    assert_eq!(p.charge_cap, idx as u8);
                    assert_eq!(p.init_quality, 0);
                    assert_eq!(
                        p.recipe.recipe_spec.grade_thresholds,
                        r.recipe_spec.grade_thresholds
                    );
                    assert_eq!(p.recipe.recipe_spec.min_quality, r.recipe_spec.min_quality);
                    assert_eq!(
                        p.recipe.protocol_case.recipe.grade_thresholds,
                        r.protocol_case.recipe.grade_thresholds
                    );
                }
            }
        }
    }
    let _ = std::mem::size_of::<CosmicSweepConfig>();
}

#[test]
fn test_cosmic_sweep_step_and_macro_modes_raw_fields() {
    use bench_runner::mission::{CosmicSweepConfig, run_cosmic_sweep};

    // Mock step adapter: spends at most 1 SSH (even when cap=2 on U1392) to verify actual charges_used < charges_cap,
    // rejects recipe 36205 as unsupported to verify unsupported handling, and handles U31/36206 NormalHqFinal hq_prob.
    let py_step = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "sweep-step", "solver_name": "Sweep Step",
            "mode": "step", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "BasicTouch", "BasicSynthesis", "Groundwork"],
            "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        rid = msg["case"]["recipe_id"]
        if rid == 36205:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": False, "reason": "skip_36205"}), flush=True)
        else:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "prepare_wall_ms": 0.5}), flush=True)
    elif op == "step":
        st = msg["state"]
        legal = set(msg["legal_actions"])
        if st["step"] == 1 and "StellarSteadyHand" in legal:
            act = "StellarSteadyHand"
        elif st["step"] <= 2 and "BasicTouch" in legal:
            act = "BasicTouch"
        elif "Groundwork" in legal:
            act = "Groundwork"
        else:
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let cfg_step = CosmicSweepConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_step),
        solver_id: "sweep-step".to_string(),
        solver_label: "Sweep Step".to_string(),
        episodes: 3,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 10000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 10000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: Some(vec!["U31".to_string(), "U1392".to_string()]),
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let rep_step = run_cosmic_sweep(&cfg_step).expect("step sweep failed");
    // U31: 36205 (c=0,1 unsupported) + 36206 (c=0,1 supported) + U1392: 37984 (c=0,1,2 supported) = 7 cases
    assert_eq!(rep_step.cases.len(), 7);
    assert_eq!(rep_step.meta.supported_cases, 5);
    assert_eq!(rep_step.meta.unsupported_cases, 2);

    // Check U1392 c=2: cap is 2, actual charges_used must be 1 (only spent on step 1!)
    let u1392_c2 = rep_step
        .cases
        .iter()
        .find(|c| c.recipe_id == 37984 && c.charge_cap == 2)
        .unwrap();
    assert!(u1392_c2.supported);
    assert_eq!(u1392_c2.episodes.len(), 3);
    for ep in &u1392_c2.episodes {
        assert_eq!(ep.charges_cap, 2);
        assert_eq!(ep.charges_used, 1);
        assert!(ep.buff_actions >= 1);
        assert!(ep.action_steps >= 1);
        assert!(ep.standard_live_sim_sec > ep.ideal_gcd_sim_sec);
        assert!(ep.wall_ms >= 0.0);
    }

    // Check macro mode sweep: 1 solve_macro per case replayed across 3 episodes
    let py_macro = r#"
import json, sys
calls = 0
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "sweep-macro", "solver_name": "Sweep Macro",
            "mode": "macro", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "BasicTouch", "Groundwork"],
            "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        calls += 1
        acts = ["StellarSteadyHand", "BasicTouch", "Groundwork", "Groundwork", "Groundwork", "Groundwork"]
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "actions": acts}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_macro = cfg_step.clone();
    cfg_macro.solver_cmd = py_cmd(py_macro);
    cfg_macro.solver_id = "sweep-macro".to_string();
    cfg_macro.only_missions = Some(vec!["U1392".to_string()]);
    let rep_macro = run_cosmic_sweep(&cfg_macro).expect("macro sweep failed");
    assert_eq!(rep_macro.cases.len(), 3);
    for c in &rep_macro.cases {
        assert!(c.supported);
        assert!(c.macro_solve_wall_ms.is_some());
        assert_eq!(c.episodes.len(), 3);
        // c=0 skips SSH as 1 skipped duty action; c=1 and c=2 spend 1 SSH
        if c.charge_cap == 0 {
            assert_eq!(c.episodes[0].charges_used, 0);
            assert_eq!(c.episodes[0].macro_skipped_duty_actions, 1);
        } else {
            assert_eq!(c.episodes[0].charges_used, 1);
            assert_eq!(c.episodes[0].macro_skipped_duty_actions, 0);
        }
    }
}

#[test]
fn test_cosmic_dp_parity_against_online_mission_engine() {
    use bench_runner::mission::{
        CosmicSweepConfig, DpPolicyKind, evaluate_cosmic_sweep_dp, run_cosmic_sweep,
    };

    // Build a scaled deterministic dataset with the exact real topologies of U31, U586, U1065, U1060, U1392, U1396
    // so every craft finishes in 2-5 steps deterministically and charge caps meaningfully change quality/score.
    let raw = fs::read_to_string(mission_dataset_path()).unwrap();
    let mut ds_json: serde_json::Value = serde_json::from_str(&raw).unwrap();
    let target_ids: [u64; 6] = [31, 586, 1065, 1060, 1392, 1396];
    let mut selected = Vec::new();
    for m in ds_json["missions"].as_array().unwrap() {
        let mid = m["mission_id"].as_u64().unwrap();
        if !target_ids.contains(&mid) {
            continue;
        }
        let mut mc = m.clone();
        if mid == 1396 {
            // Short timed window so Stage 0 -> Stage 1 -> Stage 2 transitions and deadline cutoff are exercised
            mc["time_limit_sec"] = json!(18);
            mc["stages"][0]["recover_time_sec"] = json!(12);
            mc["stages"][1]["recover_time_sec"] = json!(15);
            mc["supply_items"][0]["initial_qty"] = json!(999);
        }
        for r in mc["recipes"].as_array_mut().unwrap() {
            r["max_progress"] = json!(100);
            r["difficulty"] = json!(100);
            r["max_quality"] = json!(2000);
            r["target_quality"] = json!(2000);
            if r["required_quality"].as_u64().unwrap() > 0 {
                r["required_quality"] = json!(1000);
            }
            if r["refin_thresholds"].is_array() {
                r["grade_thresholds"] = json!({"quality_tiers": [1000, 1700, 2000]});
            }
        }
        selected.push(mc);
    }
    assert_eq!(selected.len(), 6);
    ds_json["missions"] = json!(selected);
    ds_json["mission_count"] = json!(6);
    let tmp_ds = unique_temp_path("dp_online_parity", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds_json).unwrap()).unwrap();

    // Charge-sensitive deterministic mock adapter:
    // - If craft has >=1 SSH or MM charge available, spend 1 charge -> perform PreparatoryTouch (hits full 2000 quality -> 1000 pts / 100% HQ) -> BasicSynthesis.
    // - If craft has 0 charges -> perform 1 BasicTouch (~1100 quality: passes reqQ=1000, collectable=110 >= 100 -> 100 pts; or for U31 final ~55% quality -> exact hq_prob) -> BasicSynthesis.
    // Note: on U31 final (36206), if c==0 do 0 touches (quality=0 -> hq_prob=0.01? Wait: FF14 0% quality has hq_prob=0.01!).
    // To test BOTH exact zero-variance parity (0.0 tol on 5 missions) AND exact HQ expectation parity on U31 (with 100% HQ when c>=1, and 1% HQ when c==0):
    let py_parity = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "parity-mock", "solver_name": "Parity Mock",
            "mode": "step", "device": "cpu",
            "supported_actions": ["StellarSteadyHand", "MaterialMiracle", "PreparatoryTouch", "BasicTouch", "BasicSynthesis"],
            "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        cur_case = msg["case"]
        cur_rid = cur_case["recipe_id"]
        cur_ssh = cur_case["recipe"]["stellar_steady_hand_charges"]
        cur_mm = cur_case["recipe"]["material_miracle_charges"]
        has_duty = (cur_ssh > 0) or (cur_mm > 0)
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        st = msg["state"]
        legal = set(msg["legal_actions"])
        if has_duty and st["step"] == 1:
            if "StellarSteadyHand" in legal:
                act = "StellarSteadyHand"
            elif "MaterialMiracle" in legal:
                act = "MaterialMiracle"
            else:
                act = "BasicSynthesis"
        elif has_duty and st["quality"] < 2000 and "PreparatoryTouch" in legal:
            act = "PreparatoryTouch"
        elif (not has_duty) and cur_rid != 36206 and st["quality"] < 1000 and "BasicTouch" in legal:
            act = "BasicTouch"
        else:
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let sweep_cfg = CosmicSweepConfig {
        mission_dataset_path: tmp_ds.clone(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_parity),
        solver_id: "parity-mock".to_string(),
        solver_label: "Parity Mock".to_string(),
        episodes: 2,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 10000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 10000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: None,
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let sweep = run_cosmic_sweep(&sweep_cfg).expect("parity sweep failed");
    let loaded_ds = MissionDatasetFile::load(&tmp_ds).unwrap();
    let dp_report = evaluate_cosmic_sweep_dp(
        &loaded_ds,
        &sweep,
        Path::new("parity_sweep.json"),
        &tmp_ds,
        None,
    )
    .expect("parity DP failed");

    // Compare offline DP vs online MissionSimEngine on ALL 6 missions x ALL 3 policies under ideal_gcd (exact integer sec)
    for (policy_online, policy_dp) in [
        (MissionPolicy::Passthrough, DpPolicyKind::Passthrough),
        (MissionPolicy::EvenCap, DpPolicyKind::EvenCap),
        (MissionPolicy::ZeroDuty, DpPolicyKind::ZeroDuty),
    ] {
        let mut mcfg = base_mission_cfg(py_cmd(py_parity), "parity-mock");
        mcfg.mission_dataset_path = tmp_ds.clone();
        mcfg.timing_model = TimingModelKind::IdealGcd;
        mcfg.mission_policy = policy_online;
        mcfg.episodes_mission = 40; // large enough that U31 1% HQ roll matches DP expectation tightly
        mcfg.condition_model_override = Some("deterministic_normal".to_string());
        let online_rep = run_mission_benchmark(&mcfg).expect("online parity run failed");

        let dp_blk = &dp_report.timings["ideal_gcd"].policies[policy_dp.as_str()];
        for om in &online_rep.per_mission {
            let dm = dp_blk
                .per_mission
                .iter()
                .find(|x| x.mission_id == om.mission_id)
                .unwrap();
            assert!(dm.supported && om.supported);

            if om.mission_id == 31 && policy_dp == DpPolicyKind::ZeroDuty {
                // U31 with 0 quality has hq_prob = 0.01 (1% per final craft), so 40 MC episodes match within 3 sigma (~70 pts)
                assert!(
                    (dm.expected_score - om.mean_mission_score).abs() <= 75.0,
                    "U31 zero_duty score mismatch: dp={} online={}",
                    dm.expected_score,
                    om.mean_mission_score
                );
            } else {
                // Exact zero-variance match across U31(with duty), U586, U1065, U1060, U1392, U1396!
                assert!(
                    (dm.expected_score - om.mean_mission_score).abs() < 1e-6,
                    "mission U{} policy {} score mismatch: dp={} online={}",
                    om.mission_id,
                    policy_dp.as_str(),
                    dm.expected_score,
                    om.mean_mission_score
                );
                assert!(
                    (dm.gold_rate - om.gold_rate).abs() < 1e-6,
                    "mission U{} policy {} gold_rate mismatch: dp={} online={}",
                    om.mission_id,
                    policy_dp.as_str(),
                    dm.gold_rate,
                    om.gold_rate
                );
                assert!(
                    (dm.stage1_rate - om.stage1_clear_rate).abs() < 1e-6,
                    "mission U{} policy {} stage1 mismatch: dp={} online={}",
                    om.mission_id,
                    policy_dp.as_str(),
                    dm.stage1_rate,
                    om.stage1_clear_rate
                );
                assert!(
                    (dm.stage2_rate - om.stage2_clear_rate).abs() < 1e-6,
                    "mission U{} policy {} stage2 mismatch: dp={} online={}",
                    om.mission_id,
                    policy_dp.as_str(),
                    dm.stage2_rate,
                    om.stage2_clear_rate
                );
                assert!(
                    (dm.avg_crafts - om.attempted_crafts_mean).abs() < 1e-6,
                    "mission U{} policy {} avg_crafts mismatch: dp={} online={}",
                    om.mission_id,
                    policy_dp.as_str(),
                    dm.avg_crafts,
                    om.attempted_crafts_mean
                );
            }
        }
    }

    // Verify dp_optimal >= every baseline on all 6 missions
    let std_policies = &dp_report.timings["ideal_gcd"].policies;
    let dp_opt = &std_policies["dp_optimal"];
    for m_opt in &dp_opt.per_mission {
        for base_name in ["passthrough", "even_cap", "zero_duty", "cap_first", "cap_second"] {
            let m_base = std_policies[base_name]
                .per_mission
                .iter()
                .find(|x| x.mission_id == m_opt.mission_id)
                .unwrap();
            if m_opt.mission_type == MissionType::ScoreTimed3Stage {
                assert!(
                    m_opt.expected_score + 1e-9 >= m_base.expected_score,
                    "dp_optimal ({}) < {} ({}) on U{}",
                    m_opt.expected_score,
                    base_name,
                    m_base.expected_score,
                    m_opt.mission_id
                );
            } else {
                assert!(
                    m_opt.gold_rate + 1e-9 >= m_base.gold_rate,
                    "dp_optimal gold ({}) < {} ({}) on U{}",
                    m_opt.gold_rate,
                    base_name,
                    m_base.gold_rate,
                    m_opt.mission_id
                );
            }
        }
    }

    let _ = fs::remove_file(&tmp_ds);
}

#[test]
fn test_cosmic_dp_optimality_shadow_clock_and_unclamped_charges() {
    use bench_runner::mission::{
        CosmicSweepCaseResult, CosmicSweepEpisode, CosmicSweepMeta, CosmicSweepReport,
        MissionResolutionOptions, TimingModelKind, derive_sweep_cases, evaluate_cosmic_sweep_dp,
    };
    use bench_runner::proc_monitor::HardwareInfo;
    use bench_runner::protocol::{SolverCapabilities, SolverMode};

    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    let opts = MissionResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Dataset,
        timing_model: TimingModelKind::StandardLive,
    };
    let planned = derive_sweep_cases(&ds, &opts, None, None).unwrap();

    // Synthesize a sweep report across all 10 missions where:
    // - On U1067 (37530 -> 37531, 1 SSH): 37530 succeeds 100% even at c=0 (saving SSH for 37531!);
    //   37531 succeeds 0% at c=0 and 100% at c=1!
    //   -> passthrough/cap_first burn SSH on 37530 (0% Gold), while dp_optimal chooses c*=0 on 37530 -> 100% Gold!
    // - On U1396 (38199, 240s, 4 SSH, +2/+6 refunds):
    //   - c=0 -> 300 pts (65% quality), 55s std_live, 48s ideal_gcd, 0 charges used
    //   - c=1 -> 1000 pts (100% quality), 55s std_live, 48s ideal_gcd, 1 charge used, 40s gcd_overrun_sec!
    //   - c>=2 -> 1000 pts (100% quality), 55s std_live, 48s ideal_gcd, burns ALL cap charges (wasting pool!)
    //   -> dp_optimal picks c=1 per craft (strictly beating passthrough which burns 4 on craft 1 and zero_duty!)
    //   -> standard_live_shadow has +40s overrun/craft (100s/craft instead of 60s/craft), strictly lowering score!
    //   -> ideal_gcd (51s/craft vs 60s/craft) achieves strictly higher score than standard_live!
    let mut cases = Vec::new();
    for p in &planned {
        let rid = p.recipe.recipe_spec.recipe_id;
        let max_q = p.recipe.recipe_spec.max_quality;
        let max_p = p.recipe.recipe_spec.max_progress;
        let cap = p.charge_cap;

        let (completed, quality, used, std_sec, ideal_sec, overrun_sec) = match rid {
            37530 => (true, max_q, cap.min(1), 50.0, 45.0, 0.0),
            37531 => {
                if cap >= 1 {
                    (true, max_q, 1, 60.0, 54.0, 0.0)
                } else {
                    (false, 0, 0, 60.0, 54.0, 0.0)
                }
            }
            38199 => {
                if cap == 0 {
                    (true, (max_q * 65) / 100, 0, 55.0, 48.0, 40.0)
                } else if cap == 1 {
                    (true, max_q, 1, 55.0, 48.0, 40.0)
                } else {
                    (true, max_q, cap, 55.0, 48.0, 40.0)
                }
            }
            _ => (true, max_q, cap.min(1), 40.0, 35.0, 0.0),
        };

        let ep = CosmicSweepEpisode {
            episode_idx: 0,
            seed: 1,
            outcome: if completed { "completed" } else { "failed" }.to_string(),
            completed,
            final_progress: if completed { max_p } else { 0 },
            max_progress: max_p,
            quality,
            max_quality: max_q,
            hq_prob: if completed && p.recipe.item_eval_kind.uses_hq_roll() {
                1.0
            } else {
                0.0
            },
            charges_cap: cap,
            charges_used: used,
            steps: 20,
            action_steps: 15,
            buff_actions: 5,
            standard_live_sim_sec: std_sec,
            ideal_gcd_sim_sec: ideal_sec,
            gcd_overrun_sec: overrun_sec,
            gcd_overrun_subsequent_sec: overrun_sec,
            wall_ms: 10.0,
            prepare_wall_ms: 0.0,
            reported_prepare_wall_ms: None,
            illegal_attempts: 0,
            timeouts: 0,
            max_steps_hit: false,
            macro_skipped: 0,
            macro_skipped_duty_actions: 0,
        };
        cases.push(CosmicSweepCaseResult {
            case_key: p.case_key.clone(),
            mission_id: p.mission_id.clone(),
            mission_unit_id: p.mission_unit_id,
            recipe_id: rid,
            recipe_key: p.recipe.recipe_spec.id.clone(),
            role: p.recipe.role,
            crafter_profile: p.resolved_profile_key.clone(),
            splendorous_good_bonus: p.splendorous_good_bonus,
            init_quality: p.init_quality,
            duty_action: p.duty_action,
            charge_cap: cap,
            max_progress: max_p,
            max_quality: max_q,
            required_quality: p.recipe.recipe_spec.required_quality,
            grade_thresholds: p.recipe.recipe_spec.grade_thresholds,
            supported: true,
            unsupported_reason: None,
            episodes_run: 1,
            completion_rate: if completed { 1.0 } else { 0.0 },
            max_quality_rate: if completed && quality >= max_q { 1.0 } else { 0.0 },
            mean_quality_ratio: if completed {
                f64::from(quality) / f64::from(max_q)
            } else {
                0.0
            },
            mean_charges_used: f64::from(used),
            mean_standard_live_sim_sec: std_sec,
            mean_ideal_gcd_sim_sec: ideal_sec,
            mean_gcd_overrun_sec: overrun_sec,
            mean_wall_ms: 10.0,
            macro_solve_wall_ms: None,
            macro_actions: None,
            mm_idle_exhausted_episodes: None,
            illegal_count: 0,
            timeout_count: 0,
            max_steps_hits: 0,
            illegal_events: Vec::new(),
            peak_rss_mib: 10.0,
            cpu_core_ms: 10.0,
            cpu_pct: 10.0,
            max_threads: 1,
            episodes: vec![ep],
        });
    }

    let sweep = CosmicSweepReport {
        meta: CosmicSweepMeta {
            schema_version: "cosmic_sweep_v1".to_string(),
            generated_at_utc: "2026-01-01T00:00:00Z".to_string(),
            solver_id: "synth".to_string(),
            solver_label: "Synthetic".to_string(),
            solver_name: "Synthetic".to_string(),
            solver_mode: SolverMode::Step,
            solver_device: "cpu".to_string(),
            solver_version: "1.0".to_string(),
            solver_capabilities: SolverCapabilities::default(),
            solver_cmd: "synth".to_string(),
            mission_dataset_path: mission_dataset_path().display().to_string(),
            profile: "era_bis".to_string(),
            episodes_per_case: 1,
            max_steps: 250,
            seed_isolation: "test".to_string(),
            seed_domain_env: "cosmic-sweep-env-v1:".to_string(),
            seed_domain_solver: "cosmic-sweep-solver-v1:".to_string(),
            env_salt_mode: "default_public_salt".to_string(),
            orb_model_override: OrbModelOverride::Dataset,
            budget_ms: 50,
            macro_budget_ms: 15000,
            threads: 1,
            isolate_per_case: false,
            force_specialist: false,
            condition_model_override: None,
            macro_shadow_policy: "subsequent_uncached_solve_overrun".to_string(),
            only_missions: None,
            only_recipes: None,
            hardware: HardwareInfo::collect(),
            total_cases: cases.len(),
            supported_cases: cases.len(),
            unsupported_cases: 0,
            total_wall_ms: 100.0,
            global_peak_rss_mib: 10.0,
            total_cpu_core_ms: 10.0,
            total_cpu_core_hours: 0.0,
        },
        cases,
    };

    let dp = evaluate_cosmic_sweep_dp(
        &ds,
        &sweep,
        Path::new("synth.json"),
        &mission_dataset_path(),
        None,
    )
    .expect("synthetic DP failed");

    // 1) U1067: dp_optimal saves SSH for final (c*=0 on 37530) -> 100% Gold vs passthrough 0% Gold!
    let std_live = &dp.timings["standard_live"].policies;
    let u1067_opt = std_live["dp_optimal"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1067)
        .unwrap();
    let u1067_pt = std_live["passthrough"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1067)
        .unwrap();
    assert_eq!(u1067_opt.optimal_first_craft_c, Some(0));
    assert_eq!(u1067_opt.gold_rate, 1.0);
    assert_eq!(u1067_pt.gold_rate, 0.0);

    // 2) U1396: dp_optimal picks c=1 per craft, clears Stage 1 & 2 (unclamped +2/+6 -> 12 total charges!),
    //    strictly beats passthrough and zero_duty!
    let u1396_opt_std = std_live["dp_optimal"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1396)
        .unwrap();
    let u1396_pt_std = std_live["passthrough"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1396)
        .unwrap();
    let u1396_zd_std = std_live["zero_duty"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1396)
        .unwrap();
    let u1396_opt_shadow = dp.timings["standard_live_shadow"].policies["dp_optimal"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1396)
        .unwrap();
    let u1396_opt_ideal = dp.timings["ideal_gcd"].policies["dp_optimal"]
        .per_mission
        .iter()
        .find(|m| m.mission_id == 1396)
        .unwrap();

    assert_eq!(u1396_opt_std.optimal_first_craft_c, Some(1));
    assert_eq!(u1396_opt_std.stage1_rate, 1.0);
    assert_eq!(u1396_opt_std.stage2_rate, 1.0);
    assert_eq!(u1396_opt_std.avg_charges_unlocked, 12.0);
    assert!(u1396_opt_std.expected_score > u1396_pt_std.expected_score);
    assert!(u1396_opt_std.expected_score > u1396_zd_std.expected_score);
    assert!(
        u1396_opt_shadow.expected_score < u1396_opt_std.expected_score,
        "shadow clock with +40s overrun/craft must yield strictly lower score than standard_live"
    );
    assert!(
        u1396_opt_ideal.expected_score > u1396_opt_std.expected_score,
        "ideal_gcd (51s/craft) must beat standard_live (60s/craft) on timed 3-stage U1396"
    );
}

#[test]
fn test_cosmic_sweep_and_dp_cli_end_to_end() {
    use std::process::Command;

    let bin = env!("CARGO_BIN_EXE_bench-runner");
    let py_mock = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "cli-mock", "solver_name": "CLI Mock",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let sweep_out = unique_temp_path("cli_sweep_out", "json");
    let dp_out = unique_temp_path("cli_dp_out", "json");

    let s_status = Command::new(bin)
        .args([
            "--mode",
            "cosmic-sweep",
            "--mission-dataset",
            mission_dataset_path().to_str().unwrap(),
            "--gear-profile",
            "era_bis_bare",
            "--episodes",
            "2",
            "--only-missions",
            "U1060,U1392",
            "--solver-cmd",
            &py_cmd(py_mock),
            "--solver-id",
            "cli-mock",
            "--solver-label",
            "CLI Mock",
            "--out",
            sweep_out.to_str().unwrap(),
        ])
        .output()
        .expect("failed to execute bench-runner cosmic-sweep");
    assert!(
        s_status.status.success(),
        "cosmic-sweep CLI failed: {}",
        String::from_utf8_lossy(&s_status.stderr)
    );

    let d_status = Command::new(bin)
        .args([
            "--mode",
            "cosmic-dp",
            "--mission-dataset",
            mission_dataset_path().to_str().unwrap(),
            "--sweep-input",
            sweep_out.to_str().unwrap(),
            "--only-missions",
            "U1060,U1392",
            "--out",
            dp_out.to_str().unwrap(),
        ])
        .output()
        .expect("failed to execute bench-runner cosmic-dp");
    assert!(
        d_status.status.success(),
        "cosmic-dp CLI failed: {}",
        String::from_utf8_lossy(&d_status.stderr)
    );

    let dp_json: serde_json::Value =
        serde_json::from_str(&fs::read_to_string(&dp_out).unwrap()).unwrap();
    assert_eq!(dp_json["meta"]["schema_version"], "cosmic_dp_v1");
    assert_eq!(dp_json["meta"]["profile"], "era_bis_bare");
    for tv in ["standard_live", "standard_live_shadow", "ideal_gcd"] {
        assert!(dp_json["timings"][tv].is_object(), "missing timing view {tv}");
        for pol in ["dp_optimal", "passthrough", "even_cap", "zero_duty"] {
            assert_eq!(
                dp_json["timings"][tv]["policies"][pol]["per_mission"]
                    .as_array()
                    .unwrap()
                    .len(),
                2
            );
        }
    }

    let _ = fs::remove_file(&sweep_out);
    let _ = fs::remove_file(&dp_out);
}

#[test]
fn test_cosmic_sweep_only_cases_and_child_core_pinning_env() {
    use bench_runner::client::parse_core_list;
    use bench_runner::mission::{CosmicSweepConfig, run_cosmic_sweep};

    assert_eq!(parse_core_list("2").unwrap(), vec![2]);
    assert_eq!(parse_core_list("8-10,2,2").unwrap(), vec![2, 8, 9, 10]);
    assert!(parse_core_list("5-2").is_err());

    let py_check = r#"
import json, os, sys
cpus_allowed = ""
try:
    for line in open("/proc/self/status"):
        if line.startswith("Cpus_allowed_list:"):
            cpus_allowed = line.split(":", 1)[1].strip()
            break
except OSError:
    pass
env_ok = (
    os.environ.get("RAYON_NUM_THREADS") == "2"
    and os.environ.get("OMP_NUM_THREADS") == "1"
    and os.environ.get("DOTNET_gcServer") == "0"
)
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "pin-mock", "solver_name": f"pin={cpus_allowed};env_ok={env_ok}",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let target_key = "r37984__e73_pen_fp_ns_150__iq0__stellar_steady_hand_c2".to_string();
    let cfg = CosmicSweepConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_check),
        solver_id: "pin-mock".to_string(),
        solver_label: "Pin Mock".to_string(),
        episodes: 2,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 10000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 10000,
        threads: 2,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: None,
        only_recipes: None,
        only_cases: Some(vec![target_key.clone()]),
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: Some("0".to_string()),
        reuse_macro_from: None,
    };

    let rep = run_cosmic_sweep(&cfg).expect("pin-cores only-cases sweep failed");
    assert_eq!(rep.cases.len(), 1);
    assert_eq!(rep.cases[0].case_key, target_key);
    assert!(
        rep.meta.solver_name.contains("env_ok=True"),
        "expected child thread/GC env injection, got {}",
        rep.meta.solver_name
    );
    #[cfg(target_os = "linux")]
    assert!(
        rep.meta.solver_name.contains("pin=0;"),
        "expected child pinned to core 0, got {}",
        rep.meta.solver_name
    );
}

#[test]
fn test_blind_m1_standard_live_200ms_exact_parity_vs_online_engine() {
    use bench_runner::mission::{CosmicSweepConfig, evaluate_cosmic_sweep_dp, run_cosmic_sweep};

    // Craft takes 2 action steps under standard_live: 3.2s + 3.2s = 6.4s + 5.0s overhead = 11.4s.
    // With time_limit_sec = 23:
    //   Craft 0 finishes at 11.4s (rem 11.6s > 5.0s)
    //   Craft 1 finishes at 22.8s <= 23.0s (rem 0.2s <= 5.0s -> stops)
    // Old 1s div_ceil rounded 11.4s -> 12s per craft (24s > 23s -> Craft 1 aborted!).
    // With 200ms ticks, 11.4s = 57 ticks, 23.0s = 115 ticks -> 2 * 57 = 114 <= 115 -> EXACT parity!
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["id"] = json!("m1_200ms_exact");
    u1396["time_limit_sec"] = json!(23);
    u1396["duty_action"]["total_charges"] = json!(1);
    // Keep thresholds unreachable so we test pure 2-craft 22.8s <= 23.0s boundary
    u1396["stages"][0]["threshold"] = json!(5000);
    u1396["stages"][1]["threshold"] = json!(9000);
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([u1396]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("blind_m1_200ms", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py_2step = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m1-2step", "solver_name": "M1 2-Step",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut m_cfg = base_mission_cfg(py_cmd(py_2step), "m1-2step");
    m_cfg.mission_dataset_path = tmp_ds.clone();
    m_cfg.episodes_mission = 2;
    m_cfg.timing_model = TimingModelKind::StandardLive;
    m_cfg.mission_policy = MissionPolicy::ZeroDuty;
    m_cfg.condition_model_override = Some("deterministic_normal".to_string());
    let online = run_mission_benchmark(&m_cfg).expect("online m1 test failed");

    let s_cfg = CosmicSweepConfig {
        mission_dataset_path: tmp_ds.clone(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_2step),
        solver_id: "m1-2step".to_string(),
        solver_label: "M1 2-Step".to_string(),
        episodes: 2,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 10000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 10000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: None,
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let sweep = run_cosmic_sweep(&s_cfg).expect("sweep m1 test failed");
    let loaded_ds = MissionDatasetFile::load(&tmp_ds).unwrap();
    let dp = evaluate_cosmic_sweep_dp(&loaded_ds, &sweep, Path::new("mem"), &tmp_ds, None)
        .expect("dp m1 test failed");
    let _ = fs::remove_file(&tmp_ds);

    assert_eq!(dp.meta.dp_time_tick_ms, 200);
    assert!((dp.meta.dp_time_resolution_sec - 0.2).abs() < 1e-9);

    let on_m = &online.per_mission[0];
    let dp_m = &dp.timings["standard_live"].policies["zero_duty"].per_mission[0];
    assert_eq!(on_m.completed_crafts_mean, 2.0, "online must finish 2 crafts in 22.8s <= 23.0s");
    assert_eq!(
        dp_m.avg_completed_crafts, 2.0,
        "200ms DP must also finish 2 crafts in 22.8s <= 23.0s (no +0.4s/craft bias)"
    );
    assert!((dp_m.expected_score - on_m.mean_mission_score).abs() < 1e-6);
}

#[test]
fn test_blind_h1_shadow_clock_prepare_wall_ms_step_and_macro() {
    use bench_runner::mission::{CosmicSweepConfig, evaluate_cosmic_sweep_dp, run_cosmic_sweep};

    // Part A: Step adapter sleeps 40ms in episode_start but self-reports prepare_wall_ms=0.0.
    // With craft_overhead_sec=0.02 in temp dataset, runner must measure start_wall_ms >= 35ms
    // (NOT trust 0.0!) and record gcd_overrun_subsequent_sec > 0 while gcd_overrun_sec == 0.
    let mut ds: Value =
        serde_json::from_str(&fs::read_to_string(mission_dataset_path()).unwrap()).unwrap();
    ds["timing_models"]["standard_live"]["craft_overhead_sec"] = json!(0.02);
    let mut u1396 = ds["missions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|m| m["mission_id"] == 1396)
        .unwrap()
        .clone();
    u1396["id"] = json!("h1_shadow_prep");
    u1396["time_limit_sec"] = json!(15);
    u1396["duty_action"]["total_charges"] = json!(0);
    u1396["stages"][0]["threshold"] = json!(5000);
    u1396["stages"][1]["threshold"] = json!(9000);
    u1396["recipes"][0]["max_progress"] = json!(100);
    u1396["recipes"][0]["difficulty"] = json!(100);
    u1396["recipes"][0]["max_quality"] = json!(100);
    u1396["recipes"][0]["target_quality"] = json!(100);
    ds["missions"] = json!([u1396]);
    ds["mission_count"] = json!(1);
    let tmp_ds = unique_temp_path("blind_h1_shadow", "json");
    fs::write(&tmp_ds, serde_json::to_string_pretty(&ds).unwrap()).unwrap();

    let py_step_lie = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h1-step", "solver_name": "H1 Step",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        time.sleep(0.05)
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "prepare_wall_ms": 0.0}), flush=True)
    elif op == "step":
        act = "BasicTouch" if msg["state"]["quality"] < 100 else "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let mut cfg = CosmicSweepConfig {
        mission_dataset_path: tmp_ds.clone(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_step_lie),
        solver_id: "h1-step".to_string(),
        solver_label: "H1 Step".to_string(),
        episodes: 2,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 10000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 10000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: None,
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let step_sweep = run_cosmic_sweep(&cfg).expect("H1 step sweep failed");
    let ep0 = &step_sweep.cases[0].episodes[0];
    assert!(
        ep0.prepare_wall_ms >= 40.0,
        "runner must measure authoritative prepare_wall_ms >= 40ms, got {}",
        ep0.prepare_wall_ms
    );
    assert_eq!(ep0.reported_prepare_wall_ms, Some(0.0));
    assert!(
        ep0.gcd_overrun_subsequent_sec > 0.02,
        "subsequent craft overrun must capture start_wall - overhead > 0.02s, got {}",
        ep0.gcd_overrun_subsequent_sec
    );

    // Part B: Macro adapter sleeps 50ms in solve_macro -> prepare_wall_ms >= 40ms and
    // gcd_overrun_subsequent_sec > 0.02s.
    let py_macro_slow = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h1-macro", "solver_name": "H1 Macro",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicTouch", "BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        time.sleep(0.05)
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "actions": ["BasicTouch", "BasicSynthesis"]}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    cfg.solver_cmd = py_cmd(py_macro_slow);
    cfg.solver_id = "h1-macro".to_string();
    let mut macro_sweep = run_cosmic_sweep(&cfg).expect("H1 macro sweep failed");
    let m_ep0 = &macro_sweep.cases[0].episodes[0];
    assert!(m_ep0.prepare_wall_ms >= 40.0);
    assert!(m_ep0.gcd_overrun_subsequent_sec > 0.02);

    // Verify DP StandardLiveShadow uses gcd_overrun_subsequent_sec ONLY on craft_idx > 0
    // (craft 0 takes 6.42s, craft 1 with 10s subsequent overrun takes 16.42s -> aborts at 15s,
    //  leaving exactly 1 completed craft instead of 2 under StandardLive!).
    for ep in &mut macro_sweep.cases[0].episodes {
        ep.gcd_overrun_sec = 0.0;
        ep.gcd_overrun_subsequent_sec = 10.0;
    }
    let loaded_ds = MissionDatasetFile::load(&tmp_ds).unwrap();
    let dp = evaluate_cosmic_sweep_dp(&loaded_ds, &macro_sweep, Path::new("mem"), &tmp_ds, None)
        .expect("H1 shadow DP failed");
    let _ = fs::remove_file(&tmp_ds);

    let live_m = &dp.timings["standard_live"].policies["zero_duty"].per_mission[0];
    let shad_m = &dp.timings["standard_live_shadow"].policies["zero_duty"].per_mission[0];
    assert_eq!(live_m.avg_completed_crafts, 2.0);
    assert_eq!(
        shad_m.avg_completed_crafts, 1.0,
        "StandardLiveShadow must keep craft 0 (0 overrun) and abort craft 1 (10s subsequent overrun)"
    );
    assert!(shad_m.expected_score < live_m.expected_score);
}

#[test]
fn test_blind_h2_h3_crash_kept_in_denominator_and_strict_charge_cap_check() {
    use bench_runner::mission::{CosmicSweepConfig, evaluate_cosmic_sweep_dp, run_cosmic_sweep};

    // Part A (H2): Adapter succeeds hello, then crashes on every episode_start / respawn ->
    // sweep MUST keep supported=true with 0% completion (NOT mark supported=false and drop from DP!).
    let py_crash = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "h2-crash", "solver_name": "H2 Crash",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        sys.exit(1)
"#;
    let cfg = CosmicSweepConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_crash),
        solver_id: "h2-crash".to_string(),
        solver_label: "H2 Crash".to_string(),
        episodes: 3,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: Some(vec!["U1060".to_string()]),
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let crash_sweep = run_cosmic_sweep(&cfg).expect("H2 crash sweep failed");
    assert_eq!(crash_sweep.cases.len(), 2);
    for c in &crash_sweep.cases {
        assert!(c.supported, "runtime crash must stay supported=true, not drop from denominator");
        assert_eq!(c.episodes_run, 3);
        assert_eq!(c.completion_rate, 0.0);
    }

    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    let dp_crash = evaluate_cosmic_sweep_dp(
        &ds,
        &crash_sweep,
        Path::new("mem"),
        &mission_dataset_path(),
        Some(&["U1060".to_string()]),
    )
    .unwrap();
    let m_crash = &dp_crash.timings["standard_live"].policies["dp_optimal"].per_mission[0];
    assert!(m_crash.supported, "crashed solver must stay in DP denominator with 0 score");
    assert_eq!(m_crash.expected_score, 0.0);
    assert_eq!(dp_crash.timings["standard_live"].policies["dp_optimal"].summary.overall.supported_count, 1);

    // Part B (H3):
    // B1: c=0 unsupported, c=1 supported -> ALL policies MUST return supported=false.
    let mut no_c0 = crash_sweep.clone();
    no_c0.cases[0].supported = false;
    no_c0.cases[0].unsupported_reason = Some("no_c0".to_string());
    no_c0.cases[0].episodes.clear();
    let dp_no_c0 = evaluate_cosmic_sweep_dp(
        &ds,
        &no_c0,
        Path::new("mem"),
        &mission_dataset_path(),
        Some(&["U1060".to_string()]),
    )
    .unwrap();
    for pol in ["dp_optimal", "zero_duty", "passthrough", "even_cap"] {
        assert!(
            !dp_no_c0.timings["standard_live"].policies[pol].per_mission[0].supported,
            "missing c=0 must mark policy {pol} unsupported"
        );
    }

    // B2: c=0 supported, c=1 unsupported on U1060 (mission_c_max=1):
    // zero_duty & dp_optimal -> supported=true; passthrough & even_cap (requesting alloc=1 <= 1) -> supported=false!
    let mut no_c1 = crash_sweep.clone();
    no_c1.cases[1].supported = false;
    no_c1.cases[1].unsupported_reason = Some("no_duty_action".to_string());
    no_c1.cases[1].episodes.clear();
    let dp_no_c1 = evaluate_cosmic_sweep_dp(
        &ds,
        &no_c1,
        Path::new("mem"),
        &mission_dataset_path(),
        Some(&["U1060".to_string()]),
    )
    .unwrap();
    assert!(dp_no_c1.timings["standard_live"].policies["zero_duty"].per_mission[0].supported);
    assert!(dp_no_c1.timings["standard_live"].policies["dp_optimal"].per_mission[0].supported);
    assert!(
        !dp_no_c1.timings["standard_live"].policies["passthrough"].per_mission[0].supported,
        "passthrough requesting unsupported c=1 <= mission_c_max must NOT silently fall back to c=0"
    );
    assert!(
        !dp_no_c1.timings["standard_live"].policies["even_cap"].per_mission[0].supported,
        "even_cap requesting unsupported c=1 <= mission_c_max must NOT silently fall back to c=0"
    );
}

#[test]
fn test_blind_m2_m3_timed3_stage_tiebreak_and_macro_zero_step_timeout_guard() {
    use bench_runner::mission::{CosmicSweepConfig, evaluate_cosmic_sweep_dp, run_cosmic_sweep};

    // Part A (M3): Macro solver returns graceful 0-step timeout for all caps on U1396 ->
    // DP must stop after 1 craft (avg_crafts == 1.0), NOT spin 47-139 crafts!
    let py_macro_to = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "m3-to", "solver_name": "M3 Timeout",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "solve_macro":
        print(json.dumps({
            "req_id": msg["req_id"], "ok": True, "supported": True,
            "actions": [], "reason": "timeout", "timed_out": True, "truncated": True
        }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cfg = CosmicSweepConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_macro_to),
        solver_id: "m3-to".to_string(),
        solver_label: "M3 Timeout".to_string(),
        episodes: 2,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: Some(vec!["U1396".to_string()]),
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let to_sweep = run_cosmic_sweep(&cfg).expect("M3 timeout sweep failed");
    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    let dp_to = evaluate_cosmic_sweep_dp(
        &ds,
        &to_sweep,
        Path::new("mem"),
        &mission_dataset_path(),
        Some(&["U1396".to_string()]),
    )
    .unwrap();
    for pol in ["dp_optimal", "passthrough", "even_cap", "zero_duty"] {
        let m = &dp_to.timings["standard_live"].policies[pol].per_mission[0];
        assert!(m.supported);
        assert_eq!(m.expected_score, 0.0);
        assert_eq!(
            m.avg_crafts, 1.0,
            "policy {pol} must abort 0-step macro timeout after 1 craft, got {}",
            m.avg_crafts
        );
    }

    // Part B (M2): Synthesize Stage 0 -> Stage 1 unlock on U1396 (c=0 hits 1000 pts in 230s,
    // leaving 10s + 180s = 190s in Stage 1; c=0 in Stage 1 takes 230s > 190s -> times out mid-craft;
    // c=1 fails with 0 pts in 10s). Both give 0 additional score in Stage 1, and BOTH already achieved
    // Stage 1 -> stage1_rate MUST be 1.0 and tie-break must NOT penalize c=0 for timing out!
    let mut m2_sweep = to_sweep.clone();
    m2_sweep.meta.solver_mode = bench_runner::protocol::SolverMode::Step;
    for c in &mut m2_sweep.cases {
        for ep in &mut c.episodes {
            if c.charge_cap == 0 {
                ep.outcome = "completed".to_string();
                ep.completed = true;
                ep.quality = c.max_quality;
                ep.charges_used = 0;
                ep.steps = 70;
                ep.standard_live_sim_sec = 225.0; // + 5s overhead = 230s
                ep.ideal_gcd_sim_sec = 225.0;
                ep.timeouts = 0;
            } else {
                ep.outcome = "failed".to_string();
                ep.completed = false;
                ep.quality = 0;
                ep.charges_used = 1;
                ep.steps = 3;
                ep.standard_live_sim_sec = 10.0; // + 5s = 15s
                ep.ideal_gcd_sim_sec = 10.0;
                ep.timeouts = 0;
            }
        }
    }
    let dp_m2 = evaluate_cosmic_sweep_dp(
        &ds,
        &m2_sweep,
        Path::new("mem"),
        &mission_dataset_path(),
        Some(&["U1396".to_string()]),
    )
    .unwrap();
    let m2_opt = &dp_m2.timings["standard_live"].policies["dp_optimal"].per_mission[0];
    assert_eq!(m2_opt.stage1_rate, 1.0);
    assert_eq!(m2_opt.expected_score, 1000.0);
    // In Stage 1 (rem_time=190s), c=0 times out with 0 charges spent while c=1 burns 1 charge;
    // with M2 fixed, both report stage1=1.0 so c=0 wins the smaller-cap tie-break (avg_charges_used == 0.0)!
    assert_eq!(
        m2_opt.avg_charges_used, 0.0,
        "M2 fix must keep stage1=1.0 on Stage-1 timeout so smaller c=0 wins tie-break without burning charges"
    );
}

#[test]
fn test_16tier_specialist_profile_propagates_to_sweep_and_engine_legal_actions() {
    use bench_runner::mission::{CosmicSweepConfig, run_cosmic_sweep};

    let ds = MissionDatasetFile::load(&mission_dataset_path()).unwrap();
    assert_eq!(ds.profile_meta.len(), 16, "expected 16 orthogonal logical profiles");
    assert_eq!(ds.player_stat_profiles.len(), 32, "expected 32 concrete profiles (16 x 2 eras)");

    // 1. Verify all 16 logical profiles resolve cleanly across all 10 missions and match factor flags
    for (logical_id, meta) in &ds.profile_meta {
        let opts = MissionResolutionOptions {
            profile: logical_id.clone(),
            max_steps: 250,
            force_specialist: false,
            condition_model_override: None,
            orb_model_override: OrbModelOverride::Dataset,
            timing_model: TimingModelKind::StandardLive,
        };
        for m in &ds.missions {
            let rm = ds.resolve_mission(m, &opts).unwrap();
            assert_eq!(rm.splendorous_good_bonus, meta.tool_175);
            for r in &rm.recipes {
                assert_eq!(r.crafter_spec.specialist, meta.specialist);
                assert_eq!(r.protocol_case.crafter.specialist, meta.specialist);
                assert_eq!(r.crafter_spec.splendorous_good_bonus, meta.tool_175);
            }
        }
    }

    // 2. Verify legacy aliases resolve identically to their canonical 16-tier counterparts
    for (alias, canonical) in [
        ("era_bis_bare", "pen_no_ns_150"),
        ("era_bis", "pen_fp_ns_150"),
        ("current_lv100_175tool", "pen_fp_ns_175"),
    ] {
        for m in &ds.missions {
            let ra = ds
                .resolve_mission(
                    m,
                    &MissionResolutionOptions {
                        profile: alias.to_string(),
                        max_steps: 250,
                        force_specialist: false,
                        condition_model_override: None,
                        orb_model_override: OrbModelOverride::Dataset,
                        timing_model: TimingModelKind::StandardLive,
                    },
                )
                .unwrap();
            let rc = ds
                .resolve_mission(
                    m,
                    &MissionResolutionOptions {
                        profile: canonical.to_string(),
                        max_steps: 250,
                        force_specialist: false,
                        condition_model_override: None,
                        orb_model_override: OrbModelOverride::Dataset,
                        timing_model: TimingModelKind::StandardLive,
                    },
                )
                .unwrap();
            assert_eq!(ra.resolved_profile_key, rc.resolved_profile_key);
            assert_eq!(ra.splendorous_good_bonus, rc.splendorous_good_bonus);
            assert_eq!(ra.recipes[0].crafter_spec.craftsmanship, rc.recipes[0].crafter_spec.craftsmanship);
            assert_eq!(ra.recipes[0].crafter_spec.control, rc.recipes[0].crafter_spec.control);
            assert_eq!(ra.recipes[0].crafter_spec.max_cp, rc.recipes[0].crafter_spec.max_cp);
            assert_eq!(ra.recipes[0].crafter_spec.specialist, rc.recipes[0].crafter_spec.specialist);
        }
    }

    // 3. End-to-end specialist propagation in BOTH sweep.rs and engine.rs on `pen_fp_sp_150`:
    // mock adapter asserts `case.crafter.specialist == True`, asserts all 3 specialist skills
    // (`HeartAndSoul`, `CarefulObservation`, `QuickInnovation`) appear in `legal_actions` with
    // 3 CarefulObservation charges, and actually casts `CarefulObservation` -> `QuickInnovation` -> `BasicSynthesis`!
    let py_spec = r#"
import json, sys
checked_ep = False
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "spec-check", "solver_name": "Specialist Check",
            "mode": "step", "device": "cpu",
            "supported_actions": ["HeartAndSoul", "CarefulObservation", "QuickInnovation", "BasicSynthesis"],
            "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        c = msg["case"]["crafter"]
        if not c.get("specialist", False) or c.get("craftsmanship") != 5831 or c.get("control") != 5596 or c.get("max_cp") != 791:
            print(json.dumps({"req_id": msg["req_id"], "ok": False, "error": f"bad specialist crafter: {c}"}), flush=True)
        else:
            checked_ep = True
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        legal = set(msg["legal_actions"])
        buffs = msg["state"]["buffs"]
        if msg["state"]["step"] == 1 and buffs.get("careful_observation_charges") == 3:
            assert checked_ep
            if not {"HeartAndSoul", "CarefulObservation", "QuickInnovation"}.issubset(legal):
                print(json.dumps({"req_id": msg["req_id"], "ok": False, "error": f"missing specialist skills: {sorted(legal)} {buffs}"}), flush=True)
            else:
                print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "CarefulObservation"}), flush=True)
        elif buffs.get("quick_innovation_available") and "QuickInnovation" in legal:
            assert buffs.get("careful_observation_charges") == 2
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "QuickInnovation"}), flush=True)
        elif buffs.get("heart_and_soul_available") and "HeartAndSoul" in legal:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "HeartAndSoul"}), flush=True)
        else:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let sweep_cfg = CosmicSweepConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "pen_fp_sp_150".to_string(),
        solver_cmd: py_cmd(py_spec),
        solver_id: "spec-check".to_string(),
        solver_label: "Specialist Check".to_string(),
        episodes: 1,
        budget_ms: 500,
        macro_budget_ms: 5000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 1000,
        macro_timeout_grace_ms: 2000,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: Some(vec!["U1060".to_string()]),
        only_recipes: None,
        only_cases: None,
        max_steps: 250,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let s_rep = run_cosmic_sweep(&sweep_cfg).expect("specialist sweep failed");
    assert_eq!(s_rep.cases.len(), 2);
    for c in &s_rep.cases {
        assert!(c.supported);
        assert_eq!(c.illegal_count, 0, "specialist actions must be legal in sweep.rs");
        assert_eq!(c.crafter_profile, "e73_pen_fp_sp_150");
    }

    let mut m_cfg = base_mission_cfg(py_cmd(py_spec), "spec-check");
    m_cfg.profile = "pen_fp_sp_150".to_string();
    m_cfg.only_missions = Some(vec!["U1060".to_string()]);
    m_cfg.episodes_mission = 1;
    m_cfg.mission_policy = MissionPolicy::ZeroDuty;
    m_cfg.condition_model_override = Some("deterministic_normal".to_string());
    let m_rep = run_mission_benchmark(&m_cfg).expect("specialist mission engine failed");
    assert_eq!(m_rep.per_mission[0].illegal_count, 0, "specialist actions must be legal in engine.rs");
    assert_eq!(m_rep.per_mission[0].crafter_profile, "e73_pen_fp_sp_150");
}

#[test]
fn test_sweep_consecutive_prepare_timeout_circuit_breaker() {
    use bench_runner::mission::{CosmicSweepConfig, run_cosmic_sweep};
    // 1) Always timing out on episode_start must trip the 2-strike breaker instead of running all 6 episodes,
    //    while still recording supported=true and all 6 episodes as prepare_timeout (kept in DP denominator).
    let py_always_hang = r##"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "prep-hang", "solver_name": "Prep Hang",
            "mode": "step", "device": "cpu",
            "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        time.sleep(5.0)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    let t0 = std::time::Instant::now();
    let cfg = CosmicSweepConfig {
        mission_dataset_path: mission_dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: py_cmd(py_always_hang),
        solver_id: "prep-hang".to_string(),
        solver_label: "Prep Hang".to_string(),
        episodes: 6,
        budget_ms: 200,
        macro_budget_ms: 2000,
        prepare_timeout_ms: 250,
        step_timeout_grace_ms: 200,
        macro_timeout_grace_ms: 500,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_case: false,
        only_missions: Some(vec!["U1060".to_string()]),
        only_recipes: None,
        only_cases: Some(vec!["r37520__e73_pen_fp_ns_150__iq0__stellar_steady_hand_c0".to_string()]),
        max_steps: 50,
        sample_interval_ms: 20,
        force_specialist: false,
        condition_model_override: Some("deterministic_normal".to_string()),
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        pin_cores: None,
        reuse_macro_from: None,
    };
    let rep = run_cosmic_sweep(&cfg).expect("sweep with prepare timeout should succeed");
    let elapsed_ms = t0.elapsed().as_millis();
    assert_eq!(rep.cases.len(), 1);
    let c = &rep.cases[0];
    assert!(c.supported, "prepare_timeout must remain supported=true in denominator");
    assert_eq!(c.episodes_run, 6);
    assert_eq!(c.episodes.len(), 6);
    assert_eq!(c.timeout_count, 6);
    assert_eq!(c.illegal_count, 0);
    assert_eq!(c.completion_rate, 0.0);
    for (i, ep) in c.episodes.iter().enumerate() {
        assert_eq!(ep.episode_idx, i);
        assert_eq!(ep.outcome, "prepare_timeout");
        assert!(!ep.completed);
        assert_eq!(ep.timeouts, 1);
    }
    // 2 strikes x 250ms = ~500ms + respawn overhead, strictly less than 6 x 250ms = 1500ms
    assert!(
        c.episodes[2].wall_ms == 0.0 && c.episodes[5].wall_ms == 0.0,
        "breaker-filled episodes 2..5 must have wall_ms=0.0"
    );
    assert!(
        elapsed_ms < 1400,
        "2-strike breaker should abort after 2 strikes, not wait all 6 (elapsed={elapsed_ms}ms)"
    );

    // 2) Single transient prepare_timeout on ep0 followed by success on ep1..2 must NOT trip the breaker.
    let py_transient = r##"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "prep-once", "solver_name": "Prep Once",
            "mode": "step", "device": "cpu",
            "supported_actions": ["BasicSynthesis"], "version": "1.0"
        }), flush=True)
    elif op == "episode_start":
        if msg["episode_id"].endswith("#ep0"):
            time.sleep(5.0)
        else:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    let mut cfg2 = cfg;
    cfg2.solver_cmd = py_cmd(py_transient);
    cfg2.solver_id = "prep-once".to_string();
    cfg2.episodes = 3;
    let rep2 = run_cosmic_sweep(&cfg2).expect("transient prepare timeout sweep failed");
    let c2 = &rep2.cases[0];
    assert!(c2.supported);
    assert_eq!(c2.episodes.len(), 3);
    assert_eq!(c2.episodes[0].outcome, "prepare_timeout");
    assert_ne!(c2.episodes[1].outcome, "prepare_timeout");
    assert_ne!(c2.episodes[2].outcome, "prepare_timeout");
    assert_eq!(c2.timeout_count, 1);
}
