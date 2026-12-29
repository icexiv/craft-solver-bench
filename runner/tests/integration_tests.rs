use bench_runner::dataset::{CaseResolutionOptions, DatasetFile};
use bench_runner::evaluator::{
    EffectiveStatus, RunConfig, classify_effective_status, run_benchmark,
};
use bench_runner::proc_monitor::ProcWindowMonitor;
use bench_runner::protocol::SolverMode;
use bench_runner::rng::{
    DEFAULT_ENV_SALT, EpisodeRng, SEED_ISOLATION_SCHEME, SplitMix64, generate_random_env_salt,
    sha256,
};
use bench_runner::sim::{
    Action, Condition, ConditionModel, CrafterSpec, ObjectiveType, OrbModelOverride, RecipeSpec,
    SimEngine, SimState, evaluate_episode_score, ff14_hq_prob,
};
use serde_json::json;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::process::{Command, Stdio};

fn dataset_path() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../dataset/recipes_2x_to_7x.json")
}

#[allow(clippy::too_many_arguments)]
fn sample_recipe_and_crafter(
    level: u8,
    recipe_job_level: u8,
    manipulation: bool,
    specialist: bool,
    is_expert: bool,
    splendorous: bool,
    ssh_charges: u8,
    mm_charges: u8,
) -> (RecipeSpec, CrafterSpec) {
    let mut probs = BTreeMap::new();
    probs.insert("Normal".to_string(), 0.1835);
    probs.insert("Good".to_string(), 0.1331);
    probs.insert("Centered".to_string(), 0.1341);
    probs.insert("Sturdy".to_string(), 0.1074);
    probs.insert("Pliant".to_string(), 0.1458);
    probs.insert("Malleable".to_string(), 0.0945);
    probs.insert("Primed".to_string(), 0.1092);
    probs.insert("Robust".to_string(), 0.0924);

    let recipe = RecipeSpec {
        id: "test_recipe".to_string(),
        recipe_id: 38246,
        job: "CRP".to_string(),
        recipe_level: 776,
        class_job_level: recipe_job_level,
        stars: 5,
        max_progress: 11250,
        max_quality: 31520,
        target_quality: 31500,
        min_quality: if is_expert { 31500 } else { 0 },
        required_quality: if is_expert { 31500 } else { 0 },
        grade_thresholds: [31500, 31500, 31500],
        initial_quality: 0,
        max_durability: 60,
        progress_divider: 180,
        quality_divider: 180,
        progress_modifier: 100,
        quality_modifier: 100,
        is_expert,
        is_collectable: false,
        is_cosmic: ssh_charges > 0 || mm_charges > 0,
        can_hq: !is_expert,
        conditions_flag: 1523,
        condition_model: ConditionModel::from_dataset_spec("expert_markov", &probs, level, 776),
        objective_type: if is_expert {
            ObjectiveType::HardThreshold
        } else {
            ObjectiveType::HqMaxQuality
        },
        stellar_steady_hand_charges: ssh_charges,
        material_miracle_charges: mm_charges,
    };

    let crafter = CrafterSpec {
        profile_name: "test".to_string(),
        level,
        craftsmanship: 5811,
        control: 5576,
        max_cp: 776,
        manipulation,
        specialist,
        splendorous_good_bonus: splendorous,
        base_progress: 324,
        base_quality: 344,
    };
    (recipe, crafter)
}

#[test]
fn test_lv50_and_lv100_skill_unlocks() {
    // 2.x Lv50 crafter: no Manipulation, no MuscleMemory, no CarefulSynthesis, no Groundwork, no TrainedEye, no TrainedPerfection
    let (recipe50, crafter50) = sample_recipe_and_crafter(50, 50, false, false, false, false, 0, 0);
    let mut s50 = SimState::initial(&recipe50, &crafter50);
    let legal = SimEngine::legal_actions(&s50, &recipe50, &crafter50);

    assert!(legal.contains(&Action::BasicSynthesis));
    assert!(legal.contains(&Action::BasicTouch));
    assert!(legal.contains(&Action::StandardTouch));
    assert!(legal.contains(&Action::MasterMend));
    assert!(legal.contains(&Action::WasteNot));
    assert!(legal.contains(&Action::WasteNot2));
    assert!(legal.contains(&Action::Veneration));
    assert!(legal.contains(&Action::Innovation));
    assert!(legal.contains(&Action::GreatStrides));
    assert!(legal.contains(&Action::FinalAppraisal));
    assert!(legal.contains(&Action::RapidSynthesis));
    assert!(legal.contains(&Action::HastyTouch));
    assert!(legal.contains(&Action::Observe));

    // Must NOT be unlocked at Lv50:
    for forbidden in [
        Action::MuscleMemory,
        Action::Reflect,
        Action::CarefulSynthesis,
        Action::Manipulation,
        Action::PrudentTouch,
        Action::AdvancedTouch,
        Action::PreparatoryTouch,
        Action::Groundwork,
        Action::DelicateSynthesis,
        Action::IntensiveSynthesis,
        Action::TrainedEye,
        Action::HeartAndSoul,
        Action::CarefulObservation,
        Action::PrudentSynthesis,
        Action::TrainedFinesse,
        Action::StellarSteadyHand,
        Action::RefinedTouch,
        Action::QuickInnovation,
        Action::DaringTouch,
        Action::ImmaculateMend,
        Action::TrainedPerfection,
        Action::MaterialMiracle,
    ] {
        assert!(
            !legal.contains(&forbidden),
            "Lv50 must not allow {forbidden:?}"
        );
    }
    // Byregot's Blessing requires IQ >= 1
    assert!(!legal.contains(&Action::ByregotsBlessing));
    s50.buffs.inner_quiet = 1;
    assert!(SimEngine::is_legal(
        &s50,
        &recipe50,
        &crafter50,
        Action::ByregotsBlessing
    ));

    // TrainedEye unlocked at Lv100 on Lv50 non-expert step 1, forbidden on expert or step > 1
    let (recipe_non_exp, crafter100) =
        sample_recipe_and_crafter(100, 50, true, true, false, false, 2, 1);
    let s100 = SimState::initial(&recipe_non_exp, &crafter100);
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::TrainedEye
    ));
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::StellarSteadyHand
    ));
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::MaterialMiracle
    ));
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::TrainedPerfection
    ));
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::HeartAndSoul
    ));
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::QuickInnovation
    ));
    assert!(SimEngine::is_legal(
        &s100,
        &recipe_non_exp,
        &crafter100,
        Action::CarefulObservation
    ));

    // TrainedEye forbidden on expert recipe even with level gap >= 10
    let (recipe_exp, _) = sample_recipe_and_crafter(100, 50, true, true, true, false, 0, 0);
    let s_exp = SimState::initial(&recipe_exp, &crafter100);
    assert!(!SimEngine::is_legal(
        &s_exp,
        &recipe_exp,
        &crafter100,
        Action::TrainedEye
    ));
}

#[test]
fn test_observable_robust_mechanics_and_monte_carlo_stationary() {
    let mut probs = BTreeMap::new();
    probs.insert("Normal".to_string(), 0.1835);
    probs.insert("Good".to_string(), 0.1331);
    probs.insert("Centered".to_string(), 0.1341);
    probs.insert("Sturdy".to_string(), 0.1074);
    probs.insert("Pliant".to_string(), 0.1458);
    probs.insert("Malleable".to_string(), 0.0945);
    probs.insert("Primed".to_string(), 0.1092);
    probs.insert("Robust".to_string(), 0.0924);

    let model = ConditionModel::from_dataset_spec("expert_markov", &probs, 100, 776);
    assert_eq!(model.protocol_name(), "iid");
    assert_eq!(Condition::ALL.len(), 11);
    assert_eq!("Robust".parse::<Condition>().unwrap(), Condition::Robust);
    assert_eq!(Condition::Robust.as_str(), "Robust");

    // 1. Deterministic Robust -> Sturdy (100%) transition, symmetric with GoodOmen -> Good
    assert_eq!(
        model.next_distribution(Condition::Robust),
        vec![(Condition::Sturdy, 1.0)]
    );
    for u in [0.0f32, 0.25, 0.5, 0.999] {
        assert_eq!(model.sample_next(Condition::Robust, u), Condition::Sturdy);
    }

    // 2. Current-step physics: Robust halves durability cost identically to Sturdy (with WasteNot stacking),
    //    while keeping 1.0x progress/quality, normal CP cost, and normal success rate.
    let (recipe, crafter) = sample_recipe_and_crafter(100, 100, true, false, true, false, 0, 0);
    let mut s_robust = SimState::initial(&recipe, &crafter);
    s_robust.condition = Condition::Robust;
    let mut s_sturdy = s_robust;
    s_sturdy.condition = Condition::Sturdy;
    let mut s_normal = s_robust;
    s_normal.condition = Condition::Normal;

    for act in [
        Action::BasicSynthesis,
        Action::Groundwork,
        Action::PrudentTouch,
        Action::PreparatoryTouch,
        Action::RapidSynthesis,
        Action::BasicTouch,
        Action::MasterMend,
    ] {
        assert_eq!(
            SimEngine::durability_cost(&s_robust, act),
            SimEngine::durability_cost(&s_sturdy, act),
            "Robust durability cost must match Sturdy for {act:?}"
        );
        assert_eq!(
            SimEngine::cp_cost(&s_robust, act),
            SimEngine::cp_cost(&s_normal, act)
        );
        assert_eq!(
            SimEngine::success_rate(&s_robust, act),
            SimEngine::success_rate(&s_normal, act)
        );
        assert_eq!(
            SimEngine::progress_gain(&s_robust, &crafter, act),
            SimEngine::progress_gain(&s_normal, &crafter, act)
        );
        assert_eq!(
            SimEngine::quality_gain(&s_robust, &recipe, &crafter, act),
            SimEngine::quality_gain(&s_normal, &recipe, &crafter, act)
        );
    }
    assert_eq!(SimEngine::durability_cost(&s_robust, Action::BasicSynthesis), 5);
    assert_eq!(SimEngine::durability_cost(&s_robust, Action::Groundwork), 10);
    assert_eq!(SimEngine::durability_cost(&s_robust, Action::PrudentTouch), 3);

    s_robust.buffs.waste_not = 4;
    assert_eq!(SimEngine::durability_cost(&s_robust, Action::BasicSynthesis), 3);
    assert_eq!(SimEngine::durability_cost(&s_robust, Action::Groundwork), 5);
    s_robust.buffs.trained_perfection_active = true;
    assert_eq!(SimEngine::durability_cost(&s_robust, Action::Groundwork), 0);

    // 3. Monte Carlo 200k-step stationary distribution check for observable Robust -> Sturdy (100%)
    let mut rng = SplitMix64::new(987654321);
    let n_steps = 200_000usize;
    let mut cond = Condition::Normal;
    let mut robust_cnt = 0usize;
    let mut sturdy_cnt = 0usize;
    let mut after_robust_total = 0usize;
    let mut after_robust_sturdy = 0usize;

    for _ in 0..n_steps {
        let was_robust = cond == Condition::Robust;
        let next = model.sample_next(cond, rng.next_f32());
        if was_robust {
            after_robust_total += 1;
            if next == Condition::Sturdy {
                after_robust_sturdy += 1;
            }
        }
        match next {
            Condition::Robust => robust_cnt += 1,
            Condition::Sturdy => sturdy_cnt += 1,
            _ => {}
        }
        cond = next;
    }

    assert!(after_robust_total > 10_000);
    assert_eq!(after_robust_sturdy, after_robust_total);

    let ps = 0.1074f64;
    let pr = 0.0924f64;
    let expected_pi_robust = pr / (1.0 + pr); // ~0.08458
    let expected_pi_sturdy = (ps + pr) / (1.0 + pr); // ~0.18290
    let emp_pi_robust = robust_cnt as f64 / n_steps as f64;
    let emp_pi_sturdy = sturdy_cnt as f64 / n_steps as f64;
    assert!(
        (emp_pi_robust - expected_pi_robust).abs() < 0.005,
        "empirical pi(Robust) {emp_pi_robust:.5} != theoretical {expected_pi_robust:.5}"
    );
    assert!(
        (emp_pi_sturdy - expected_pi_sturdy).abs() < 0.005,
        "empirical pi(Sturdy) {emp_pi_sturdy:.5} != theoretical {expected_pi_sturdy:.5}"
    );
}

#[test]
fn test_extended_actions_final_appraisal_trained_eye_material_miracle() {
    let (mut recipe, crafter) = sample_recipe_and_crafter(100, 80, true, false, false, false, 0, 2);
    recipe.max_progress = 500;
    recipe.max_quality = 4000;
    let mut s = SimState::initial(&recipe, &crafter);

    // 1. TrainedEye on step 1 -> maxes quality, costs 250 CP, 0 durability, and grants 0 Inner Quiet
    let out_te = SimEngine::apply_step(&s, &recipe, &crafter, Action::TrainedEye, true, Condition::Normal)
        .expect("TrainedEye should be legal");
    assert_eq!(out_te.cp_cost, 250);
    assert_eq!(out_te.durability_cost, 0);
    assert_eq!(out_te.next_state.quality, 4000);
    assert_eq!(out_te.next_state.durability, 60);
    assert_eq!(out_te.next_state.step, 2);
    assert_eq!(
        out_te.next_state.buffs.inner_quiet, 0,
        "TrainedEye must NOT grant Inner Quiet"
    );

    // 2. FinalAppraisal prevents completing at max_progress, clamping to max_progress - 1
    s = out_te.next_state;
    let out_fa = SimEngine::apply_step(&s, &recipe, &crafter, Action::FinalAppraisal, true, Condition::Good)
        .expect("FinalAppraisal should be legal");
    assert_eq!(out_fa.cp_cost, 1);
    assert_eq!(out_fa.next_state.step, 2); // 0-step action
    assert_eq!(out_fa.next_state.condition, Condition::Normal); // does NOT roll condition
    assert_eq!(out_fa.next_state.buffs.final_appraisal, 5);

    // Groundwork would deal 324 * 3.6 = 1166 >= 500, clamped to 499 and consumes FinalAppraisal
    let out_gw = SimEngine::apply_step(
        &out_fa.next_state,
        &recipe,
        &crafter,
        Action::Groundwork,
        true,
        Condition::Normal,
    )
    .expect("Groundwork should be legal");
    assert_eq!(out_gw.next_state.progress, 499);
    assert_eq!(out_gw.next_state.buffs.final_appraisal, 0);
    assert!(!out_gw.next_state.is_completed(&recipe));

    // 3. MaterialMiracle activates 45s timer, decrements charges, refreshes condition immediately
    let out_mm = SimEngine::apply_step(
        &out_gw.next_state,
        &recipe,
        &crafter,
        Action::MaterialMiracle,
        true,
        Condition::Pliant,
    )
    .expect("MaterialMiracle should be legal");
    assert_eq!(out_mm.next_state.material_miracle_charges, 1);
    assert_eq!(out_mm.next_state.material_miracle_left, 45);
    assert_eq!(out_mm.next_state.condition, Condition::Pliant);
    assert_eq!(out_mm.next_state.step, out_gw.next_state.step); // 0-step
    assert!(!SimEngine::is_legal(
        &out_mm.next_state,
        &recipe,
        &crafter,
        Action::MaterialMiracle
    )); // already active

    // Subsequent action ticks down MaterialMiracle seconds
    let out_obs = SimEngine::apply_step(
        &out_mm.next_state,
        &recipe,
        &crafter,
        Action::Observe,
        true,
        Condition::Sturdy,
    )
    .expect("Observe legal");
    assert_eq!(out_obs.next_state.material_miracle_left, 43); // 45 - 2s
}

#[test]
fn test_utility_hq_table_and_hard_threshold_scoring() {
    // HQ table monotonicity and known FF14 checkpoints
    let mut prev = 0.0f64;
    for q in 0..=1000 {
        let p = ff14_hq_prob(q, 1000);
        assert!(p >= prev && (0.01..=1.0).contains(&p));
        prev = p;
    }
    assert!((ff14_hq_prob(0, 1000) - 0.01).abs() < 1e-6);
    assert!((ff14_hq_prob(500, 1000) - 0.15).abs() < 1e-6);
    assert!((ff14_hq_prob(800, 1000) - 0.71).abs() < 1e-6);
    assert!((ff14_hq_prob(1000, 1000) - 1.00).abs() < 1e-6);

    // Hard threshold 7.55 Waterway: 31499 fails in-game, 31500 succeeds
    let s_fail = evaluate_episode_score(
        true,
        31499,
        31520,
        31500,
        31500,
        [31500, 31500, 31500],
        false,
        ObjectiveType::HardThreshold,
    );
    assert!(s_fail.progress_completed);
    assert!(!s_fail.in_game_completed);
    assert!(!s_fail.target_success);
    assert_eq!(s_fail.tier_reached, 0);
    assert_eq!(s_fail.utility, 0.0);

    let s_pass = evaluate_episode_score(
        true,
        31500,
        31520,
        31500,
        31500,
        [31500, 31500, 31500],
        false,
        ObjectiveType::HardThreshold,
    );
    assert!(s_pass.in_game_completed);
    assert!(s_pass.target_success);
    assert_eq!(s_pass.tier_reached, 3);
    assert_eq!(s_pass.utility, 1.0);

    // 3-tier collectable (Ishgard p2: [8500, 9700, 11400])
    let t0 = evaluate_episode_score(true, 8499, 11400, 8500, 11400, [8500, 9700, 11400], false, ObjectiveType::CollectableTiers);
    let t1 = evaluate_episode_score(true, 9000, 11400, 8500, 11400, [8500, 9700, 11400], false, ObjectiveType::CollectableTiers);
    let t2 = evaluate_episode_score(true, 10000, 11400, 8500, 11400, [8500, 9700, 11400], false, ObjectiveType::CollectableTiers);
    let t3 = evaluate_episode_score(true, 11400, 11400, 8500, 11400, [8500, 9700, 11400], false, ObjectiveType::CollectableTiers);
    assert_eq!((t0.tier_reached, t0.any_tier_success, t0.target_success), (0, false, false));
    assert_eq!((t1.tier_reached, t1.any_tier_success, t1.target_success), (1, true, false));
    assert_eq!((t2.tier_reached, t2.any_tier_success, t2.target_success), (2, true, false));
    assert_eq!((t3.tier_reached, t3.any_tier_success, t3.target_success), (3, true, true));
}

#[test]
fn test_load_real_dataset_all_56_recipes_both_profiles() {
    let ds = DatasetFile::load(&dataset_path()).expect("dataset load failed");
    assert_eq!(ds.recipes.len(), ds.recipe_count);
    assert_eq!(ds.recipes.len(), 57);
    assert_eq!(ds.seed_protocol.episode_seeds.len(), 200);

    for profile in ["era_bis", "current_lv100"] {
        let opts = CaseResolutionOptions {
            profile: profile.to_string(),
            max_steps: 250,
            force_specialist: false,
            condition_model_override: None,
            orb_model_override: OrbModelOverride::Dataset,
            duty_charge_cap: None,
        };
        for (idx, r) in ds.recipes.iter().enumerate() {
            let resolved = ds
                .resolve_recipe(idx, r, &opts)
                .unwrap_or_else(|e| panic!("failed to resolve {} under {}: {}", r.id, profile, e));
            assert!(resolved.crafter_spec.base_progress >= 1);
            assert!(resolved.crafter_spec.base_quality >= 1);
            let s0 = SimState::initial(&resolved.recipe_spec, &resolved.crafter_spec);
            let legal = SimEngine::legal_actions(&s0, &resolved.recipe_spec, &resolved.crafter_spec);
            assert!(!legal.is_empty(), "recipe {} has no legal initial actions", r.id);
        }
    }

    // Verify specific recipes:
    // - 7.55 Waterway uses 11-state observable Robust (expert_markov -> iid) & min_quality=31500
    let opts = CaseResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };
    let ww = ds
        .recipes
        .iter()
        .enumerate()
        .find(|(_, r)| r.id == "dt_7_55_aqueduct_5star")
        .unwrap();
    let res_ww = ds.resolve_recipe(ww.0, ww.1, &opts).unwrap();
    assert_eq!(res_ww.recipe_spec.condition_model.protocol_name(), "iid");
    assert_eq!(
        res_ww
            .recipe_spec
            .condition_model
            .next_distribution(Condition::Robust),
        vec![(Condition::Sturdy, 1.0)]
    );
    assert!(
        res_ww
            .protocol_case
            .recipe
            .condition_probs
            .contains_key("Robust")
    );
    assert_eq!(res_ww.recipe_spec.min_quality, 31500);
    assert_eq!(res_ww.recipe_spec.objective_type, ObjectiveType::HardThreshold);

    // - Cosmic duty actions extracted properly
    let ssh_r = ds
        .recipes
        .iter()
        .enumerate()
        .find(|(_, r)| r.id == "dt_7_51_cosmic_auxesia_master_ii_ssh4")
        .unwrap();
    let res_ssh = ds.resolve_recipe(ssh_r.0, ssh_r.1, &opts).unwrap();
    assert_eq!(res_ssh.recipe_spec.stellar_steady_hand_charges, 4);

    let mm_r = ds
        .recipes
        .iter()
        .enumerate()
        .find(|(_, r)| r.id == "dt_7_51_cosmic_auxesia_master_iii_mm4")
        .unwrap();
    let res_mm = ds.resolve_recipe(mm_r.0, mm_r.1, &opts).unwrap();
    assert_eq!(res_mm.recipe_spec.material_miracle_charges, 4);

    // - Deterministic paired seed formula check
    let s_a = EpisodeRng::derive_seed(
        ds.seed_protocol.master_seed,
        &ds.seed_protocol.episode_seeds,
        38247,
        "dt_7_55_aqueduct_5star",
        0,
    );
    let s_b = SplitMix64::mix(
        ds.seed_protocol.episode_seeds[0] ^ (38247u64.wrapping_mul(SplitMix64::GOLDEN_GAMMA)),
    );
    assert_eq!(s_a, s_b);
}

#[test]
fn test_ndjson_mock_macro_mode_end_to_end() {
    // Python mock macro solver:
    // - refuses expert recipes with supported=false
    // - on normal recipe includes a PreciseTouch (skipped when not Good) + BasicTouch + BasicSynthesis*3
    let py_script = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-macro", "solver_name": "Mock Macro",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicSynthesis", "BasicTouch", "PreciseTouch"], "version": "0.1"
        }), flush=True)
    elif op == "solve_macro":
        c = msg["case"]
        if c["recipe"]["is_expert"]:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": False, "reason": "no_expert", "actions": []}), flush=True)
        else:
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": ["PreciseTouch", "BasicTouch", "BasicSynthesis", "BasicSynthesis", "BasicSynthesis"],
                "solve_wall_ms": 1.5, "iterations": 42
            }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;

    let cmd = format!("python3 -u -c '{}'", py_script.replace('\'', "'\"'\"'"));
    let cfg = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd,
        solver_id: "mock-macro".to_string(),
        solver_label: "Mock Macro".to_string(),
        episodes_normal: 5,
        episodes_expert: 5,
        budget_ms: 50,
        macro_budget_ms: 2000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 500,
        macro_timeout_grace_ms: 1000,
        hello_timeout_ms: 5000,
        threads: 2,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_recipe: false,
        only_recipes: Some(vec![
            "arr_2_0_normal_lv50".to_string(),
            "dt_7_55_aqueduct_5star".to_string(),
        ]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };

    let report = run_benchmark(&cfg).expect("macro benchmark failed");
    assert_eq!(report.meta.max_steps, 250);
    assert_eq!(report.meta.seed_isolation, SEED_ISOLATION_SCHEME);
    assert_eq!(report.meta.env_salt_mode, "fixed");
    assert_eq!(report.meta.orb_model_override, OrbModelOverride::Dataset);
    assert_eq!(report.per_recipe.len(), 2);

    let r0 = &report.per_recipe[0];
    assert_eq!(r0.id, "arr_2_0_normal_lv50");
    assert!(r0.supported);
    assert_eq!(r0.effective_status, EffectiveStatus::Supported);
    assert_eq!(r0.broken_reason, None);
    assert_eq!(r0.max_steps_hits, 0);
    assert_eq!(r0.completion_rate, 1.0);
    assert_eq!(r0.iterations, Some(42));
    // PreciseTouch on step 1 (Normal) is always skipped!
    assert!(r0.macro_skipped_actions_mean >= 1.0);
    assert!(r0.peak_rss_mib > 0.0);

    let r1 = &report.per_recipe[1];
    assert_eq!(r1.id, "dt_7_55_aqueduct_5star");
    assert!(!r1.supported);
    assert_eq!(r1.effective_status, EffectiveStatus::Unsupported);
    assert_eq!(r1.broken_reason, None);
    assert_eq!(r1.unsupported_reason.as_deref(), Some("no_expert"));
    assert_eq!(report.summary.overall.supported_count, 1);
    assert_eq!(report.summary.overall.unsupported_count, 1);
    assert_eq!(report.summary.recipes_effective_supported, 1);
    assert_eq!(report.summary.recipes_broken, 0);
}

#[test]
fn test_ndjson_mock_step_mode_isolated_illegal_and_timeout() {
    // Mock step solver:
    // - episode 0 of arr_2_0_normal_lv50: completes cleanly with BasicSynthesis
    // - episode 1 of arr_2_0_normal_lv50: emits an illegal action (TrainedPerfection at Lv50)
    // - episode 2 of arr_2_0_normal_lv50: sleeps to trigger timeout
    let py_script = r##"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-step", "solver_name": "Mock Step",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True, "prepare_wall_ms": 0.5}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        if ep.endswith("#1"):
            act = "TrainedPerfection"
        elif ep.endswith("#2"):
            time.sleep(0.4)
            act = "BasicSynthesis"
        else:
            act = "BasicSynthesis"
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": act, "solve_wall_us": 200, "iterations": 10}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;

    let cmd = format!("python3 -u -c '{}'", py_script.replace('\'', "'\"'\"'"));
    let cfg = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd,
        solver_id: "mock-step".to_string(),
        solver_label: "Mock Step".to_string(),
        episodes_normal: 3,
        episodes_expert: 1,
        budget_ms: 50,
        macro_budget_ms: 2000,
        prepare_timeout_ms: 5000,
        step_timeout_grace_ms: 100, // 150ms total timeout -> 400ms sleep times out cleanly
        macro_timeout_grace_ms: 1000,
        hello_timeout_ms: 5000,
        threads: 1,
        max_sims: None,
        seed: 42,
        solver_args: json!({}),
        isolate_per_recipe: true,
        only_recipes: Some(vec!["arr_2_0_normal_lv50".to_string()]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };

    let report = run_benchmark(&cfg).expect("step benchmark failed");
    assert_eq!(report.per_recipe.len(), 1);
    let r = &report.per_recipe[0];
    assert!(r.supported);
    assert_eq!(r.effective_status, EffectiveStatus::Supported);
    assert_eq!(r.broken_reason, None);
    assert_eq!(r.episodes_run, 3);
    assert_eq!(r.illegal_count, 1, "episode #1 should trigger illegal_action");
    assert_eq!(r.timeout_count, 1, "episode #2 should trigger timeout");
    assert!((r.completion_rate - (1.0 / 3.0)).abs() < 1e-6);
    assert!(r.peak_rss_mib > 0.0);
    assert!(r.max_threads >= 1);
}

#[test]
fn test_proc_window_monitor_rss_cpu_and_threads() {
    let py_code = r#"
import threading, time
buf = bytearray(20 * 1024 * 1024)
for i in range(0, len(buf), 4096):
    buf[i] = 1
done = False
def burn():
    x = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 0.25:
        x = (x + 1) & 0xFFFF
t1 = threading.Thread(target=burn)
t2 = threading.Thread(target=burn)
t1.start(); t2.start()
t1.join(); t2.join()
"#;
    let mut child = Command::new("python3")
        .arg("-c")
        .arg(py_code)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn python resource test failed");

    let monitor = ProcWindowMonitor::start(child.id(), 15, true);
    let status = child.wait().expect("wait failed");
    assert!(status.success());
    let stats = monitor.finish();

    assert!(
        stats.peak_rss_mib >= 15.0,
        "expected peak RSS >= 15 MiB, got {:.2} MiB",
        stats.peak_rss_mib
    );
    assert!(
        stats.cpu_core_ms >= 20.0,
        "expected cpu_core_ms >= 20ms, got {:.2}ms",
        stats.cpu_core_ms
    );
    assert!(
        stats.max_threads >= 2,
        "expected max_threads >= 2, got {}",
        stats.max_threads
    );
    assert!(stats.samples >= 2, "expected multiple /proc samples");
}

#[test]
fn test_all_three_condition_models_and_qa_trait() {
    // 1. deterministic_normal always yields Normal
    let det = ConditionModel::from_dataset_spec("deterministic_normal", &BTreeMap::new(), 100, 776);
    for c in Condition::ALL {
        assert_eq!(det.sample_next(c, 0.42), Condition::Normal);
        assert_eq!(det.sample_fresh(0.42), Condition::Normal);
    }

    // 2. standard_markov deterministic transitions: Excellent -> Poor -> Normal, Good -> Normal
    let mut std_probs = BTreeMap::new();
    std_probs.insert("Normal".to_string(), 0.76);
    std_probs.insert("Good".to_string(), 0.20);
    std_probs.insert("Excellent".to_string(), 0.04);

    let std_lv50 = ConditionModel::from_dataset_spec("standard_markov", &std_probs, 50, 50);
    assert_eq!(std_lv50.sample_next(Condition::Excellent, 0.5), Condition::Poor);
    assert_eq!(std_lv50.sample_next(Condition::Poor, 0.5), Condition::Normal);
    assert_eq!(std_lv50.sample_next(Condition::Good, 0.5), Condition::Normal);
    let p_lv50 = std_lv50.to_protocol_probs();
    assert!((p_lv50["Good"] - 0.20).abs() < 1e-6);

    // Quality Assurance trait (Lv >= 63 on rlvl < 560) bumps Good from 0.20 -> 0.25
    let std_lv100_on_arr = ConditionModel::from_dataset_spec("standard_markov", &std_probs, 100, 50);
    let p_lv100 = std_lv100_on_arr.to_protocol_probs();
    assert!((p_lv100["Good"] - 0.25).abs() < 1e-6);
    assert!((p_lv100["Normal"] - 0.71).abs() < 1e-6);

    // 3. iid / expert_markov: GoodOmen -> Good (100%) and Robust -> Sturdy (100%)
    let mut exp_probs = BTreeMap::new();
    exp_probs.insert("Normal".to_string(), 0.40);
    exp_probs.insert("Good".to_string(), 0.20);
    exp_probs.insert("GoodOmen".to_string(), 0.20);
    exp_probs.insert("Robust".to_string(), 0.20);
    let iid = ConditionModel::from_dataset_spec("expert_markov", &exp_probs, 100, 776);
    assert_eq!(iid.protocol_name(), "iid");
    assert_eq!(iid.sample_next(Condition::GoodOmen, 0.99), Condition::Good);
    assert_eq!(iid.sample_next(Condition::Robust, 0.99), Condition::Sturdy);
}

fn hex_encode(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[test]
fn test_sha256_nist_vectors_and_seed_isolation_v2() {
    // 1. Official NIST FIPS 180-4 SHA-256 test vectors
    assert_eq!(
        hex_encode(&sha256(b"")),
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    );
    assert_eq!(
        hex_encode(&sha256(b"abc")),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
    assert_eq!(
        hex_encode(&sha256(
            b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
        )),
        "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
    );

    // 2. Domain separation formula verification
    assert_eq!(DEFAULT_ENV_SALT, 0x4943_4558_4956_5632);
    let ds = DatasetFile::load(&dataset_path()).expect("dataset load failed");
    let rec = ds
        .recipes
        .iter()
        .find(|r| r.id == "arr_2_0_normal_lv50")
        .unwrap();
    let ds_seed = EpisodeRng::derive_seed(
        ds.seed_protocol.master_seed,
        &ds.seed_protocol.episode_seeds,
        rec.recipe_id,
        &rec.id,
        0,
    );
    let (env_seed_a, solver_seed_a) =
        EpisodeRng::derive_isolated_seeds(DEFAULT_ENV_SALT, ds_seed, &rec.id, 0);
    let (env_seed_b, solver_seed_b) =
        EpisodeRng::derive_isolated_seeds(DEFAULT_ENV_SALT, ds_seed, &rec.id, 0);
    assert_eq!(env_seed_a, env_seed_b);
    assert_eq!(solver_seed_a, solver_seed_b);
    assert_ne!(env_seed_a, solver_seed_a);
    assert_ne!(env_seed_a, ds_seed);
    assert_ne!(solver_seed_a, ds_seed);

    let (env_seed_custom, solver_seed_custom) =
        EpisodeRng::derive_isolated_seeds(0x1234_5678_9ABC_DEF0, ds_seed, &rec.id, 0);
    assert_ne!(env_seed_custom, env_seed_a);
    assert_ne!(solver_seed_custom, solver_seed_a);

    // Random salt generator produces distinct entropy
    let r1 = generate_random_env_salt();
    let r2 = generate_random_env_salt();
    assert_ne!(r1, r2);

    // 3. End-to-end verification that episode_start.episode_seed receives solver_ep_seed (never env_ep_seed or dataset_seed)
    let seed_capture_path = std::env::temp_dir().join(format!(
        "bench_runner_seed_capture_{}.txt",
        std::process::id()
    ));
    let py_script = format!(
        r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({{
            "ok": True, "solver_id": "seed-check", "solver_name": "Seed Check",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }}), flush=True)
    elif op == "episode_start":
        with open({capture:?}, "w") as f:
            f.write(str(msg["episode_seed"]))
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "supported": True}}), flush=True)
    elif op == "step":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis"}}), flush=True)
    elif op == "episode_end":
        print(json.dumps({{"req_id": msg["req_id"], "ok": True}}), flush=True)
    elif op == "shutdown":
        print(json.dumps({{"ok": True}}), flush=True)
        break
"#,
        capture = seed_capture_path.to_string_lossy()
    );
    let cmd = format!("python3 -u -c '{}'", py_script.replace('\'', "'\"'\"'"));

    // Fixed default salt mode
    let cfg_fixed = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd.clone(),
        solver_id: "seed-check".to_string(),
        solver_label: "Seed Check".to_string(),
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
        only_recipes: Some(vec!["arr_2_0_normal_lv50".to_string()]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };
    let report_fixed = run_benchmark(&cfg_fixed).expect("fixed salt run failed");
    assert_eq!(report_fixed.meta.seed_isolation, SEED_ISOLATION_SCHEME);
    assert_eq!(report_fixed.meta.env_salt_mode, "fixed");
    let captured_fixed: u64 = std::fs::read_to_string(&seed_capture_path)
        .unwrap()
        .trim()
        .parse()
        .unwrap();
    assert_eq!(captured_fixed, solver_seed_a);
    assert_ne!(captured_fixed, env_seed_a);

    // Custom salt mode
    let mut cfg_custom = cfg_fixed.clone();
    cfg_custom.env_salt = Some(0x1234_5678_9ABC_DEF0);
    let report_custom = run_benchmark(&cfg_custom).expect("custom salt run failed");
    assert_eq!(report_custom.meta.env_salt_mode, "custom");
    let captured_custom: u64 = std::fs::read_to_string(&seed_capture_path)
        .unwrap()
        .trim()
        .parse()
        .unwrap();
    assert_eq!(captured_custom, solver_seed_custom);
    assert_ne!(captured_custom, env_seed_custom);

    // Random salt mode
    let mut cfg_random = cfg_fixed;
    cfg_random.random_env_salt = true;
    let report_random = run_benchmark(&cfg_random).expect("random salt run failed");
    assert_eq!(report_random.meta.env_salt_mode, "random");
    let captured_random: u64 = std::fs::read_to_string(&seed_capture_path)
        .unwrap()
        .trim()
        .parse()
        .unwrap();
    assert_ne!(captured_random, solver_seed_a);
    let _ = std::fs::remove_file(&seed_capture_path);
}

#[test]
fn test_max_steps_hits_tracking_step_and_macro() {
    // 1. Step solver that always returns Observe (costs 7 CP, 0 durability) hits max_steps=5 on every episode.
    let py_step = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "loop-step", "solver_name": "Loop Step",
            "mode": "step", "device": "cpu", "supported_actions": ["Observe"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "Observe"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cmd_step = format!("python3 -u -c '{}'", py_step.replace('\'', "'\"'\"'"));
    let cfg_step = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd_step,
        solver_id: "loop-step".to_string(),
        solver_label: "Loop Step".to_string(),
        episodes_normal: 3,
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
        only_recipes: Some(vec!["arr_2_0_normal_lv50".to_string()]),
        max_steps: 5,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };
    let report_step = run_benchmark(&cfg_step).expect("loop-step benchmark failed");
    assert_eq!(report_step.meta.max_steps, 5);
    assert_eq!(report_step.per_recipe[0].max_steps_hits, 3);
    assert_eq!(report_step.summary.overall.total_max_steps_hits, 3);
    assert_eq!(report_step.per_recipe[0].completion_rate, 0.0);

    // 2. Macro solver with 6 Observe actions followed by BasicSynthesis hits max_steps=5
    let py_macro = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "long-macro", "solver_name": "Long Macro",
            "mode": "macro", "device": "cpu", "supported_actions": ["Observe", "BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "solve_macro":
        print(json.dumps({
            "req_id": msg["req_id"], "ok": True, "supported": True,
            "actions": ["Observe", "Observe", "Observe", "Observe", "Observe", "Observe", "BasicSynthesis"],
            "solve_wall_ms": 0.5
        }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cmd_macro = format!("python3 -u -c '{}'", py_macro.replace('\'', "'\"'\"'"));
    let mut cfg_macro = cfg_step;
    cfg_macro.solver_cmd = cmd_macro;
    cfg_macro.solver_id = "long-macro".to_string();
    let report_macro = run_benchmark(&cfg_macro).expect("long-macro benchmark failed");
    assert_eq!(report_macro.meta.max_steps, 5);
    assert_eq!(report_macro.per_recipe[0].max_steps_hits, 3);
    assert_eq!(report_macro.summary.overall.total_max_steps_hits, 3);
}

#[test]
fn test_orb_model_override_dataset_vs_community() {
    let ds = DatasetFile::load(&dataset_path()).expect("dataset load failed");
    let opts_dataset = CaseResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };
    let opts_community = CaseResolutionOptions {
        profile: "era_bis".to_string(),
        max_steps: 250,
        force_specialist: false,
        condition_model_override: None,
        orb_model_override: OrbModelOverride::Community,
        duty_charge_cap: None,
    };

    let mut std_overridden = 0usize;
    let mut flag1523_overridden = 0usize;

    for (idx, r) in ds.recipes.iter().enumerate() {
        let c_ds = ds.resolve_recipe(idx, r, &opts_dataset).unwrap();
        let c_cm = ds.resolve_recipe(idx, r, &opts_community).unwrap();
        assert_eq!(c_ds.orb_override_applied, None);

        match r.id.as_str() {
            // 6.x/7.x regular recipes originally using cn_live_755 (86/12/2%) -> community QA (71/25/4%)
            "ew_6_0_normal_lv90" | "dt_7_0_normal_lv100" | "dt_7_31_cosmic_phaenna_normal_995" => {
                let p_ds = c_ds.recipe_spec.condition_model.to_protocol_probs();
                assert!((p_ds["Normal"] - 0.86).abs() < 1e-5);
                assert!((p_ds["Good"] - 0.12).abs() < 1e-5);
                assert!((p_ds["Excellent"] - 0.02).abs() < 1e-5);

                assert_eq!(c_cm.orb_override_applied, Some("community_standard_markov"));
                assert_eq!(c_cm.recipe_spec.condition_model.protocol_name(), "standard_markov");
                let p_cm = c_cm.recipe_spec.condition_model.to_protocol_probs();
                assert!((p_cm["Normal"] - 0.71).abs() < 1e-5);
                assert!((p_cm["Good"] - 0.25).abs() < 1e-5);
                assert!((p_cm["Excellent"] - 0.04).abs() < 1e-5);
            }
            // 2.x/3.x pre-QA regular recipes stay 76/20/4% under era_bis
            "arr_2_0_normal_lv50" => {
                assert_eq!(c_cm.orb_override_applied, None);
                let p_cm = c_cm.recipe_spec.condition_model.to_protocol_probs();
                assert!((p_cm["Normal"] - 0.76).abs() < 1e-5);
                assert!((p_cm["Good"] - 0.20).abs() < 1e-5);
                assert!((p_cm["Excellent"] - 0.04).abs() < 1e-5);
            }
            // flag=1523 expert recipes:
            // - 7.41 Oizys EX+ III already uses community r/ffxiv row 16 weights in dataset -> unchanged under community override
            // - 7.55 Waterway uses cn_live_755 weights in dataset -> overridden to community r/ffxiv row 16 weights under community override
            // Both preserve conditions_flag=1523 and 11-state observable Robust (Robust -> Sturdy 100%).
            "dt_7_41_cosmic_oizys_explus_iii" => {
                assert_eq!(c_ds.recipe_spec.conditions_flag, 1523);
                assert_eq!(c_cm.recipe_spec.conditions_flag, 1523);
                assert_eq!(c_cm.orb_override_applied, None);
                assert_eq!(c_ds.recipe_spec.condition_model, c_cm.recipe_spec.condition_model);
                let p_ds = c_ds.recipe_spec.condition_model.to_protocol_probs();
                assert!((p_ds["Sturdy"] - 0.08).abs() < 1e-5);
                assert!((p_ds["Robust"] - 0.10).abs() < 1e-5);
                assert_eq!(
                    c_ds.recipe_spec
                        .condition_model
                        .next_distribution(Condition::Robust),
                    vec![(Condition::Sturdy, 1.0)]
                );
            }
            "dt_7_55_aqueduct_5star" => {
                assert_eq!(c_ds.recipe_spec.condition_model.protocol_name(), "iid");
                assert_eq!(c_ds.recipe_spec.conditions_flag, 1523);
                assert_eq!(c_ds.protocol_case.recipe.conditions_flag, 1523);
                let p_ds = c_ds.recipe_spec.condition_model.to_protocol_probs();
                assert!((p_ds["Normal"] - 0.1835).abs() < 1e-5);
                assert!((p_ds["Sturdy"] - 0.1074).abs() < 1e-5);
                assert!((p_ds["Robust"] - 0.0924).abs() < 1e-5);

                assert_eq!(c_cm.orb_override_applied, Some("community_flag1523"));
                assert_eq!(c_cm.recipe_spec.conditions_flag, 1523);
                assert_eq!(c_cm.protocol_case.recipe.conditions_flag, 1523);
                assert_eq!(c_cm.recipe_spec.condition_model.protocol_name(), "iid");
                let p_cm = c_cm.recipe_spec.condition_model.to_protocol_probs();
                assert!((p_cm["Normal"] - 0.20).abs() < 1e-5);
                assert!((p_cm["Good"] - 0.12).abs() < 1e-5);
                assert!((p_cm["Centered"] - 0.15).abs() < 1e-5);
                assert!((p_cm["Sturdy"] - 0.08).abs() < 1e-5);
                assert!((p_cm["Pliant"] - 0.15).abs() < 1e-5);
                assert!((p_cm["Malleable"] - 0.10).abs() < 1e-5);
                assert!((p_cm["Primed"] - 0.10).abs() < 1e-5);
                assert!((p_cm["Robust"] - 0.10).abs() < 1e-5);
                assert_eq!(
                    c_cm.recipe_spec
                        .condition_model
                        .next_distribution(Condition::Robust),
                    vec![(Condition::Sturdy, 1.0)]
                );
            }
            // Non-1523 community expert recipes remain unchanged
            "shb_5_21_ishgard_p2_expert" | "dt_7_21_cosmic_moon_explus_iii" => {
                assert_eq!(c_cm.orb_override_applied, None);
                assert_eq!(c_ds.recipe_spec.condition_model, c_cm.recipe_spec.condition_model);
            }
            _ => {}
        }

        if c_cm.orb_override_applied == Some("community_standard_markov") {
            std_overridden += 1;
        } else if c_cm.orb_override_applied == Some("community_flag1523") {
            flag1523_overridden += 1;
        }
    }

    assert_eq!(std_overridden, 17, "expected all 17 6.x/7.x cn_live_755 regular recipes to be overridden");
    assert_eq!(
        flag1523_overridden, 1,
        "expected only cn_live_755 Waterway flag=1523 recipe to be overridden to community row 16 weights"
    );

    // Pre-QA Lv50 crafter on a cn_live_755 standard recipe under community override gets 76/20/4%
    let mut cn_std = BTreeMap::new();
    cn_std.insert("Normal".to_string(), 0.86);
    cn_std.insert("Good".to_string(), 0.12);
    cn_std.insert("Excellent".to_string(), 0.02);
    let (pre_qa, kind) = ConditionModel::from_dataset_spec_with_override(
        "standard_markov",
        &cn_std,
        50,
        700,
        15,
        OrbModelOverride::Community,
    );
    assert_eq!(kind, Some("community_standard_markov"));
    let p_pre = pre_qa.to_protocol_probs();
    assert!((p_pre["Normal"] - 0.76).abs() < 1e-5);
    assert!((p_pre["Good"] - 0.20).abs() < 1e-5);
    assert!((p_pre["Excellent"] - 0.04).abs() < 1e-5);
}

#[test]
fn test_silent_failure_broken_detection_all_rules() {
    // Direct unit checks of classify_effective_status
    // Unsupported -> Unsupported
    assert_eq!(
        classify_effective_status(false, SolverMode::Macro, Some(&[]), None, 0, 0.0, 0, 0.0),
        (EffectiveStatus::Unsupported, None)
    );
    // Rule 1a: empty macro + 0% completion -> zero_progress_macro
    assert_eq!(
        classify_effective_status(true, SolverMode::Macro, Some(&[]), None, 5, 0.0, 0, 0.0),
        (
            EffectiveStatus::Broken,
            Some("zero_progress_macro".to_string())
        )
    );
    // Rule 1b: quality-only macro (like BestCraft DP Lv100 bug) + 0% completion -> zero_progress_macro
    let q_only = vec![
        "Reflect".to_string(),
        "BasicTouch".to_string(),
        "Innovation".to_string(),
    ];
    assert_eq!(
        classify_effective_status(
            true,
            SolverMode::Macro,
            Some(&q_only),
            Some("sim_completed=false, sim_progress=0/6600"),
            5,
            0.0,
            0,
            0.0
        ),
        (
            EffectiveStatus::Broken,
            Some("zero_progress_macro".to_string())
        )
    );
    // Rule 2: macro HAS a progress action, but adapter notes report sim_completed=false & sim_progress=0/ and 0% completion
    let has_prog = vec!["Innovation".to_string(), "Groundwork".to_string()];
    assert_eq!(
        classify_effective_status(
            true,
            SolverMode::Macro,
            Some(&has_prog),
            Some("mode=bestcraft-dp; sim_completed=false, sim_progress=0/6600, sim_quality=0/12000"),
            5,
            0.0,
            0,
            0.0
        ),
        (
            EffectiveStatus::Broken,
            Some("adapter_sim_zero_progress".to_string())
        )
    );
    // Rule 3: all episodes illegal with 0 progress -> illegal_actions_zero_progress
    assert_eq!(
        classify_effective_status(true, SolverMode::Step, None, None, 5, 0.0, 5, 0.0),
        (
            EffectiveStatus::Broken,
            Some("illegal_actions_zero_progress".to_string())
        )
    );
    // Negative case: partial progress before illegal action is NOT broken
    assert_eq!(
        classify_effective_status(true, SolverMode::Step, None, None, 5, 0.0, 5, 120.0),
        (EffectiveStatus::Supported, None)
    );
    // Negative case: completing macro is effective supported
    assert_eq!(
        classify_effective_status(true, SolverMode::Macro, Some(&has_prog), None, 5, 1.0, 0, 6600.0),
        (EffectiveStatus::Supported, None)
    );

    // End-to-end macro test with 4 recipes:
    // 1. arr_2_0_normal_lv50 -> valid macro (Supported)
    // 2. dt_7_0_normal_lv100 -> quality-only macro with 0 progress (Broken: zero_progress_macro)
    // 3. dt_7_0_collectable_lv100 -> macro with skipped progress action + notes sim_completed=false, sim_progress=0/ (Broken: adapter_sim_zero_progress)
    // 4. dt_7_55_aqueduct_5star -> supported=false (Unsupported)
    let py_macro = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-broken-macro", "solver_name": "Mock Broken Macro",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicSynthesis", "BasicTouch", "Reflect", "IntensiveSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "solve_macro":
        rid = msg["case"]["id"]
        if rid == "arr_2_0_normal_lv50":
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": ["BasicSynthesis", "BasicSynthesis", "BasicSynthesis"],
                "notes": "sim_completed=true, sim_progress=500/500"
            }), flush=True)
        elif rid == "dt_7_0_normal_lv100":
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": ["Reflect", "BasicTouch", "BasicTouch"],
                "notes": "sim_completed=false, sim_progress=0/6600"
            }), flush=True)
        elif rid == "dt_7_0_collectable_lv100":
            # IntensiveSynthesis on step 1 (Normal, no H&S) is always skipped -> 0 progress, triggers Rule 2 via notes
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": ["IntensiveSynthesis"],
                "notes": "sim_completed=false, sim_progress=0/6600"
            }), flush=True)
        else:
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": False, "reason": "no_expert", "actions": []
            }), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cmd_macro = format!("python3 -u -c '{}'", py_macro.replace('\'', "'\"'\"'"));
    let cfg_macro = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd_macro,
        solver_id: "mock-broken-macro".to_string(),
        solver_label: "Mock Broken Macro".to_string(),
        episodes_normal: 3,
        episodes_expert: 3,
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
            "arr_2_0_normal_lv50".to_string(),
            "dt_7_0_normal_lv100".to_string(),
            "dt_7_0_collectable_lv100".to_string(),
            "dt_7_55_aqueduct_5star".to_string(),
        ]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };

    let rep = run_benchmark(&cfg_macro).expect("broken macro test failed");
    assert_eq!(rep.per_recipe.len(), 4);
    assert_eq!(rep.per_recipe[0].effective_status, EffectiveStatus::Supported);
    assert_eq!(rep.per_recipe[0].broken_reason, None);

    assert!(rep.per_recipe[1].supported);
    assert_eq!(rep.per_recipe[1].effective_status, EffectiveStatus::Broken);
    assert_eq!(
        rep.per_recipe[1].broken_reason.as_deref(),
        Some("zero_progress_macro")
    );

    assert!(rep.per_recipe[2].supported);
    assert_eq!(rep.per_recipe[2].effective_status, EffectiveStatus::Broken);
    assert_eq!(
        rep.per_recipe[2].broken_reason.as_deref(),
        Some("adapter_sim_zero_progress")
    );

    assert!(!rep.per_recipe[3].supported);
    assert_eq!(rep.per_recipe[3].effective_status, EffectiveStatus::Unsupported);
    assert_eq!(rep.per_recipe[3].broken_reason, None);

    assert_eq!(rep.summary.recipes_effective_supported, 1);
    assert_eq!(rep.summary.recipes_broken, 2);
    assert_eq!(rep.summary.overall.supported_count, 3);
    assert_eq!(rep.summary.overall.unsupported_count, 1);
    assert_eq!(rep.summary.overall.recipes_effective_supported, 1);
    assert_eq!(rep.summary.overall.recipes_broken, 2);

    // End-to-end step test for Rule 3: illegal action on step 1 of every episode -> illegal_actions_zero_progress
    let py_step = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-broken-step", "solver_name": "Mock Broken Step",
            "mode": "step", "device": "cpu", "supported_actions": ["TrainedPerfection"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "TrainedPerfection"}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cmd_step = format!("python3 -u -c '{}'", py_step.replace('\'', "'\"'\"'"));
    let mut cfg_step = cfg_macro;
    cfg_step.solver_cmd = cmd_step;
    cfg_step.solver_id = "mock-broken-step".to_string();
    cfg_step.only_recipes = Some(vec!["arr_2_0_normal_lv50".to_string()]);
    let rep_step = run_benchmark(&cfg_step).expect("broken step test failed");
    assert_eq!(rep_step.per_recipe[0].effective_status, EffectiveStatus::Broken);
    assert_eq!(
        rep_step.per_recipe[0].broken_reason.as_deref(),
        Some("illegal_actions_zero_progress")
    );
    assert_eq!(rep_step.summary.recipes_effective_supported, 0);
    assert_eq!(rep_step.summary.recipes_broken, 1);
}


#[test]
fn test_failed_probabilistic_actions_preserve_muscle_memory_and_great_strides() {
    let (recipe, crafter) = sample_recipe_and_crafter(100, 100, true, false, true, false, 0, 0);

    // 1. MuscleMemory -> failed RapidSynthesis preserves MuscleMemory (only -1 turn tick: 5 -> 4)
    let s0 = SimState::initial(&recipe, &crafter);
    let after_mm = SimEngine::apply_step(
        &s0,
        &recipe,
        &crafter,
        Action::MuscleMemory,
        true,
        Condition::Normal,
    )
    .expect("MuscleMemory legal on step 1")
    .next_state;
    assert_eq!(after_mm.buffs.muscle_memory, 5);

    let failed_rapid = SimEngine::apply_step(
        &after_mm,
        &recipe,
        &crafter,
        Action::RapidSynthesis,
        false,
        Condition::Normal,
    )
    .expect("RapidSynthesis legal")
    .next_state;
    assert_eq!(failed_rapid.progress, after_mm.progress);
    assert_eq!(
        failed_rapid.buffs.muscle_memory, 4,
        "failed RapidSynthesis must keep MuscleMemory and only tick duration by 1"
    );

    // Succeeded RapidSynthesis consumes MuscleMemory completely (-> 0)
    let ok_rapid = SimEngine::apply_step(
        &failed_rapid,
        &recipe,
        &crafter,
        Action::RapidSynthesis,
        true,
        Condition::Normal,
    )
    .expect("RapidSynthesis legal")
    .next_state;
    assert!(ok_rapid.progress > failed_rapid.progress);
    assert_eq!(
        ok_rapid.buffs.muscle_memory, 0,
        "succeeded RapidSynthesis must consume MuscleMemory"
    );

    // 2. GreatStrides -> failed HastyTouch preserves GreatStrides (3 -> 2)
    let after_gs = SimEngine::apply_step(
        &ok_rapid,
        &recipe,
        &crafter,
        Action::GreatStrides,
        true,
        Condition::Normal,
    )
    .expect("GreatStrides legal")
    .next_state;
    assert_eq!(after_gs.buffs.great_strides, 3);

    let failed_hasty = SimEngine::apply_step(
        &after_gs,
        &recipe,
        &crafter,
        Action::HastyTouch,
        false,
        Condition::Normal,
    )
    .expect("HastyTouch legal")
    .next_state;
    assert_eq!(failed_hasty.quality, after_gs.quality);
    assert_eq!(
        failed_hasty.buffs.great_strides, 2,
        "failed HastyTouch must keep GreatStrides and only tick duration by 1"
    );
    assert!(!failed_hasty.buffs.expedience);

    // Succeeded HastyTouch consumes GreatStrides (-> 0) and grants Expedience at Lv96+
    let ok_hasty = SimEngine::apply_step(
        &failed_hasty,
        &recipe,
        &crafter,
        Action::HastyTouch,
        true,
        Condition::Normal,
    )
    .expect("HastyTouch legal")
    .next_state;
    assert_eq!(ok_hasty.buffs.great_strides, 0);
    assert!(ok_hasty.buffs.expedience);

    // 3. GreatStrides + Expedience -> failed DaringTouch preserves GreatStrides (3 -> 2)
    let mut gs_daring = SimEngine::apply_step(
        &ok_hasty,
        &recipe,
        &crafter,
        Action::GreatStrides,
        true,
        Condition::Normal,
    )
    .expect("GreatStrides legal")
    .next_state;
    // Simulate having Expedience active alongside GreatStrides=3 with plenty of durability
    gs_daring.durability = 60;
    gs_daring.buffs.expedience = true;
    assert_eq!(gs_daring.buffs.great_strides, 3);

    let failed_daring = SimEngine::apply_step(
        &gs_daring,
        &recipe,
        &crafter,
        Action::DaringTouch,
        false,
        Condition::Normal,
    )
    .expect("DaringTouch legal with Expedience")
    .next_state;
    assert_eq!(failed_daring.quality, gs_daring.quality);
    assert_eq!(
        failed_daring.buffs.great_strides, 2,
        "failed DaringTouch must keep GreatStrides and only tick duration by 1"
    );

    // Succeeded DaringTouch consumes GreatStrides (-> 0)
    let mut gs_daring_ok = failed_daring;
    gs_daring_ok.buffs.expedience = true;
    let ok_daring = SimEngine::apply_step(
        &gs_daring_ok,
        &recipe,
        &crafter,
        Action::DaringTouch,
        true,
        Condition::Normal,
    )
    .expect("DaringTouch legal with Expedience")
    .next_state;
    assert!(ok_daring.quality > gs_daring_ok.quality);
    assert_eq!(ok_daring.buffs.great_strides, 0);
}

#[test]
fn test_macro_crash_broken_and_macro_timeout_supported_and_runner_timings() {
    // 1. Macro solver with three cases:
    //    - arr_2_0_normal_lv50 -> normal success (verifies episode_target_success & runner_solve_wall_ms)
    //    - dt_7_0_normal_lv100 -> graceful timeout (actions=[], truncated=true, reason="timeout") -> Supported + timeout_count=1
    //    - dt_7_0_collectable_lv100 -> invalid JSON crash -> Broken(illegal_actions_zero_progress) with illegal_count==episodes_run
    let py_macro = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-macro-edge", "solver_name": "Mock Macro Edge",
            "mode": "macro", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "solve_macro":
        rid = msg["case"]["id"]
        if rid == "arr_2_0_normal_lv50":
            time.sleep(0.01)
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": ["BasicSynthesis", "BasicSynthesis", "BasicSynthesis"],
                "solve_wall_ms": 0.1
            }), flush=True)
        elif rid == "dt_7_0_normal_lv100":
            print(json.dumps({
                "req_id": msg["req_id"], "ok": True, "supported": True,
                "actions": [], "reason": "timeout", "truncated": True, "timed_out": True,
                "solve_wall_ms": 1500.0
            }), flush=True)
        else:
            print("NOT VALID JSON", flush=True)
            break
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cmd = format!("python3 -u -c '{}'", py_macro.replace('\'', "'\"'\"'"));
    let cfg = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd,
        solver_id: "mock-macro-edge".to_string(),
        solver_label: "Mock Macro Edge".to_string(),
        episodes_normal: 4,
        episodes_expert: 4,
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
            "arr_2_0_normal_lv50".to_string(),
            "dt_7_0_normal_lv100".to_string(),
            "dt_7_0_collectable_lv100".to_string(),
        ]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };

    let rep = run_benchmark(&cfg).expect("macro edge benchmark failed");
    assert_eq!(rep.per_recipe.len(), 3);

    let r0 = &rep.per_recipe[0];
    assert_eq!(r0.effective_status, EffectiveStatus::Supported);
    assert_eq!(r0.episode_target_success.len(), r0.episodes_run);
    assert_eq!(r0.solve_wall_ms, Some(0.1));
    assert!(
        r0.runner_solve_wall_ms.unwrap_or(0.0) >= 8.0,
        "runner_solve_wall_ms should reflect external wall time (~10ms), got {:?}",
        r0.runner_solve_wall_ms
    );

    let r1 = &rep.per_recipe[1];
    assert!(r1.supported);
    assert_eq!(r1.effective_status, EffectiveStatus::Supported);
    assert_eq!(r1.broken_reason, None);
    assert_eq!(r1.timeout_count, 1);
    assert_eq!(r1.episode_target_success, vec![0; 4]);
    assert!(r1.runner_solve_wall_ms.is_some());

    let r2 = &rep.per_recipe[2];
    assert!(r2.supported);
    assert_eq!(r2.illegal_count, 4);
    assert_eq!(r2.effective_status, EffectiveStatus::Broken);
    assert_eq!(
        r2.broken_reason.as_deref(),
        Some("illegal_actions_zero_progress")
    );
    assert_eq!(r2.episode_target_success, vec![0; 4]);
}

#[test]
fn test_strict_req_id_validation_and_runner_step_timing_and_episode_target_vector() {
    // 1. Omitting req_id in step response must be rejected as protocol error (no bypass via default 0)
    let py_missing_req_id = r#"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "bad-reqid", "solver_name": "Bad ReqID",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        print(json.dumps({"ok": True, "action": "BasicSynthesis"}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let cmd_bad = format!(
        "python3 -u -c '{}'",
        py_missing_req_id.replace('\'', "'\"'\"'")
    );
    let cfg_bad = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd_bad,
        solver_id: "bad-reqid".to_string(),
        solver_label: "Bad ReqID".to_string(),
        episodes_normal: 2,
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
        only_recipes: Some(vec!["arr_2_0_normal_lv50".to_string()]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };
    let rep_bad = run_benchmark(&cfg_bad).expect("bad-reqid run failed");
    assert_eq!(rep_bad.per_recipe[0].illegal_count, 2);
    assert_eq!(
        rep_bad.per_recipe[0].effective_status,
        EffectiveStatus::Broken
    );

    // 2. Step solver sleeping 5ms while reporting solve_wall_us=10 verifies runner_mean_step_ms vs step_ms_mean
    let py_step_timing = r#"
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "step-timing", "solver_name": "Step Timing",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        time.sleep(0.005)
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": "BasicSynthesis", "solve_wall_us": 10}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"#;
    let mut cfg_ok = cfg_bad;
    cfg_ok.solver_cmd = format!(
        "python3 -u -c '{}'",
        py_step_timing.replace('\'', "'\"'\"'")
    );
    cfg_ok.solver_id = "step-timing".to_string();
    let rep_ok = run_benchmark(&cfg_ok).expect("step-timing run failed");
    let r = &rep_ok.per_recipe[0];
    assert_eq!(r.episode_target_success.len(), 2);
    let expected_rate =
        r.episode_target_success.iter().map(|&v| f64::from(v)).sum::<f64>() / 2.0;
    assert!((r.target_success_rate - expected_rate).abs() < 1e-9);
    assert!((r.step_ms_mean - 0.01).abs() < 1e-6);
    assert!(
        r.runner_mean_step_ms >= 4.0,
        "runner_mean_step_ms should reflect external ~5ms step latency, got {}",
        r.runner_mean_step_ms
    );
    assert!((rep_ok.summary.overall.runner_mean_step_ms - r.runner_mean_step_ms).abs() < 1e-6);
}

#[test]
fn test_proc_monitor_instant_finish_and_rng_and_standard_markov_zero_weight() {
    // 1. ProcWindowMonitor::finish() must not sleep for the full polling interval (e.g. 500ms)
    let t0 = std::time::Instant::now();
    let monitor = ProcWindowMonitor::start(std::process::id(), 500, false);
    let stats = monitor.finish();
    let elapsed_ms = t0.elapsed().as_secs_f64() * 1000.0;
    assert!(
        elapsed_ms < 200.0,
        "Condvar wakeup should finish immediately, took {elapsed_ms:.1}ms"
    );
    assert!(
        stats.wall_ms < 200.0,
        "wall_ms must not be inflated by polling interval, got {:.1}ms",
        stats.wall_ms
    );

    // 2. StandardMarkov filters zero weights and sample_from_slice uses strict u < acc
    let mut raw = BTreeMap::new();
    raw.insert("Normal".to_string(), 0.0);
    raw.insert("Good".to_string(), 0.5);
    raw.insert("Excellent".to_string(), 0.5);
    let model = ConditionModel::from_dataset_spec("standard_markov", &raw, 50, 50);
    assert_eq!(
        model.sample_fresh(0.0),
        Condition::Good,
        "u=0.0 must never hit a 0.0-weight entry"
    );
    let proto_probs = model.to_protocol_probs();
    assert!(!proto_probs.contains_key("Normal"));

    // 3. SplitMix64::next_f32() is always strictly in [0.0, 1.0)
    let mut rng = SplitMix64::new(0x1234_5678_9ABC_DEF0);
    for _ in 0..100_000 {
        let v = rng.next_f32();
        assert!((0.0..1.0).contains(&v), "next_f32 out of [0, 1): {v}");
    }
}

#[test]
fn test_step_graceful_timeout_and_no_action_not_mislabeled_illegal() {
    // Episode #0: returns graceful TimedOut (ok=true, action=null, solver_status="TimedOut") -> timeout_count += 1, illegal_count == 0
    // Episode #1: returns graceful no_action (ok=true, action=null, reason="no_action") -> timeout_count == 0, illegal_count == 0
    // Episode #2: returns unannotated action=null (ok=true, action=null) -> illegal_count += 1
    let py_step = r##"
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    op = msg.get("op")
    if op == "hello":
        print(json.dumps({
            "ok": True, "solver_id": "mock-timeout", "solver_name": "Mock Timeout",
            "mode": "step", "device": "cpu", "supported_actions": ["BasicSynthesis"], "version": "0.1"
        }), flush=True)
    elif op == "episode_start":
        print(json.dumps({"req_id": msg["req_id"], "ok": True, "supported": True}), flush=True)
    elif op == "step":
        ep = msg["episode_id"]
        if ep.endswith("#0"):
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": None, "solver_status": "TimedOut", "solve_wall_us": 1000}), flush=True)
        elif ep.endswith("#1"):
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": None, "reason": "no_action", "solve_wall_us": 1000}), flush=True)
        else:
            print(json.dumps({"req_id": msg["req_id"], "ok": True, "action": None, "solve_wall_us": 1000}), flush=True)
    elif op == "episode_end":
        print(json.dumps({"req_id": msg["req_id"], "ok": True}), flush=True)
    elif op == "shutdown":
        print(json.dumps({"ok": True}), flush=True)
        break
"##;
    let cmd = format!("python3 -u -c '{}'", py_step.replace('\'', "'\"'\"'"));
    let cfg = RunConfig {
        dataset_path: dataset_path(),
        profile: "era_bis".to_string(),
        solver_cmd: cmd,
        solver_id: "mock-timeout".to_string(),
        solver_label: "Mock Timeout".to_string(),
        episodes_normal: 3,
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
        only_recipes: Some(vec!["arr_2_0_normal_lv50".to_string()]),
        max_steps: 250,
        sample_interval_ms: 15,
        force_specialist: false,
        condition_model_override: None,
        env_salt: None,
        random_env_salt: false,
        orb_model_override: OrbModelOverride::Dataset,
        duty_charge_cap: None,
    };
    let rep = run_benchmark(&cfg).expect("mock-timeout benchmark failed");
    let r = &rep.per_recipe[0];
    assert_eq!(r.episodes_run, 3);
    assert_eq!(r.timeout_count, 1, "graceful TimedOut must increment timeout_count");
    assert_eq!(r.illegal_count, 1, "only unannotated action=null must increment illegal_count");
    assert_eq!(r.max_steps_hits, 0);
    assert_eq!(r.effective_status, EffectiveStatus::Supported);
}
