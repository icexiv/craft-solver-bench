use bench_runner::rng::SplitMix64;
use bench_runner::sim::{
    Action, Condition, ConditionModel, CrafterSpec, ObjectiveType, RecipeSpec, SimEngine, SimState,
    ff14_hq_prob,
};
use std::collections::{BTreeMap, HashMap};

fn to_craft_sim_cond(c: Condition) -> craft_sim::types::CraftCondition {
    use craft_sim::types::CraftCondition as CC;
    match c {
        Condition::Normal => CC::Normal,
        Condition::Good => CC::Good,
        Condition::Excellent => CC::Excellent,
        Condition::Poor => CC::Poor,
        Condition::Centered => CC::Centered,
        Condition::Sturdy => CC::Sturdy,
        Condition::Pliant => CC::Pliant,
        Condition::Malleable => CC::Malleable,
        Condition::Primed => CC::Primed,
        Condition::GoodOmen => CC::GoodOmen,
        Condition::Robust => CC::Robust,
    }
}

fn to_craft_sim_action(a: Action) -> Option<craft_sim::sim::ExpertAction> {
    use craft_sim::sim::ExpertAction as EA;
    Some(match a {
        Action::MuscleMemory => EA::MuscleMemory,
        Action::Reflect => EA::Reflect,
        Action::BasicSynthesis => EA::BasicSynthesis,
        Action::CarefulSynthesis => EA::CarefulSynthesis,
        Action::Groundwork => EA::Groundwork,
        Action::RapidSynthesis => EA::RapidSynthesis,
        Action::IntensiveSynthesis => EA::IntensiveSynthesis,
        Action::PrudentSynthesis => EA::PrudentSynthesis,
        Action::BasicTouch => EA::BasicTouch,
        Action::StandardTouch => EA::StandardTouch,
        Action::AdvancedTouch => EA::AdvancedTouch,
        Action::PrudentTouch => EA::PrudentTouch,
        Action::PreparatoryTouch => EA::PreparatoryTouch,
        Action::HastyTouch => EA::HastyTouch,
        Action::DaringTouch => EA::DaringTouch,
        Action::PreciseTouch => EA::PreciseTouch,
        Action::RefinedTouch => EA::RefinedTouch,
        Action::ByregotsBlessing => EA::ByregotsBlessing,
        Action::TrainedFinesse => EA::TrainedFinesse,
        Action::DelicateSynthesis => EA::DelicateSynthesis,
        Action::Veneration => EA::Veneration,
        Action::Innovation => EA::Innovation,
        Action::GreatStrides => EA::GreatStrides,
        Action::Manipulation => EA::Manipulation,
        Action::WasteNot => EA::WasteNot,
        Action::WasteNot2 => EA::WasteNot2,
        Action::MasterMend => EA::MasterMend,
        Action::ImmaculateMend => EA::ImmaculateMend,
        Action::Observe => EA::Observe,
        Action::TricksOfTheTrade => EA::TricksOfTheTrade,
        Action::HeartAndSoul => EA::HeartAndSoul,
        Action::CarefulObservation => EA::CarefulObservation,
        Action::TrainedPerfection => EA::TrainedPerfection,
        Action::QuickInnovation => EA::QuickInnovation,
        Action::StellarSteadyHand => EA::StellarSteadyHand,
        Action::FinalAppraisal => EA::FinalAppraisal,
        Action::TrainedEye => EA::TrainedEye,
        Action::MaterialMiracle => EA::MaterialMiracle,
    })
}

fn to_raphael_action(a: Action) -> Option<raphael_sim::Action> {
    use raphael_sim::Action as RA;
    Some(match a {
        Action::BasicSynthesis => RA::BasicSynthesis,
        Action::BasicTouch => RA::BasicTouch,
        Action::MasterMend => RA::MasterMend,
        Action::Observe => RA::Observe,
        Action::TricksOfTheTrade => RA::TricksOfTheTrade,
        Action::WasteNot => RA::WasteNot,
        Action::Veneration => RA::Veneration,
        Action::StandardTouch => RA::StandardTouch,
        Action::GreatStrides => RA::GreatStrides,
        Action::Innovation => RA::Innovation,
        Action::WasteNot2 => RA::WasteNot2,
        Action::ByregotsBlessing => RA::ByregotsBlessing,
        Action::PreciseTouch => RA::PreciseTouch,
        Action::MuscleMemory => RA::MuscleMemory,
        Action::CarefulSynthesis => RA::CarefulSynthesis,
        Action::Manipulation => RA::Manipulation,
        Action::PrudentTouch => RA::PrudentTouch,
        Action::AdvancedTouch => RA::AdvancedTouch,
        Action::Reflect => RA::Reflect,
        Action::PreparatoryTouch => RA::PreparatoryTouch,
        Action::Groundwork => RA::Groundwork,
        Action::DelicateSynthesis => RA::DelicateSynthesis,
        Action::IntensiveSynthesis => RA::IntensiveSynthesis,
        Action::HeartAndSoul => RA::HeartAndSoul,
        Action::PrudentSynthesis => RA::PrudentSynthesis,
        Action::TrainedFinesse => RA::TrainedFinesse,
        Action::RefinedTouch => RA::RefinedTouch,
        Action::QuickInnovation => RA::QuickInnovation,
        Action::ImmaculateMend => RA::ImmaculateMend,
        Action::TrainedPerfection => RA::TrainedPerfection,
        Action::StellarSteadyHand => RA::StellarSteadyHand,
        Action::RapidSynthesis => RA::RapidSynthesis,
        Action::HastyTouch => RA::HastyTouch,
        Action::DaringTouch => RA::DaringTouch,
        Action::TrainedEye
        | Action::FinalAppraisal
        | Action::CarefulObservation
        | Action::MaterialMiracle => return None,
    })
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
        recipe_id: 38247,
        job: "BSM".to_string(),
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
fn test_differential_zero_error_against_craft_sim() {
    use craft_sim::sim::{
        CalibratedOrbModel, ConditionWeights, ExpertRecipeSpec, ExpertSim, ExpertState,
    };

    let mut rng = SplitMix64::new(0xDEAD_BEEF_CAFE_1234);
    let levels = [50u8, 60, 70, 80, 90, 96, 100];

    for (trial, &lv) in levels.iter().cycle().take(140).enumerate() {
        let specialist = trial % 2 == 0;
        let manip = lv >= 65 && (trial % 3 != 0);
        let splendorous = trial % 4 == 0;
        let is_expert = trial % 3 != 2;
        let recipe_job_level = if !is_expert && lv >= 80 && trial % 2 == 0 {
            lv - 10
        } else {
            lv
        };
        let ssh = if lv >= 90 && trial % 3 == 0 { 2 } else { 0 };
        let mm = 0;

        let (recipe, crafter) = sample_recipe_and_crafter(
            lv,
            recipe_job_level,
            manip,
            specialist,
            is_expert,
            splendorous,
            ssh,
            mm,
        );
        let cs_spec = ExpertRecipeSpec {
            name_cn: "diff_test".to_string(),
            recipe_level: recipe.recipe_level,
            max_progress: recipe.max_progress,
            max_quality: recipe.max_quality,
            max_durability: recipe.max_durability,
            base_progress: crafter.base_progress,
            base_quality: crafter.base_quality,
            req_craftsmanship: 0,
            job_level: crafter.level,
            max_cp: crafter.max_cp,
            is_expert,
            is_collectable: recipe.is_collectable,
            manipulation_unlocked: crafter.manipulation,
            specialist: crafter.specialist,
            conditions: ConditionWeights::calibrated_from_conditions_flag(
                1523,
                lv,
                776,
                &CalibratedOrbModel::cn_live_755(),
            ),
            recipe_id: Some(38247),
            target_quality: Some(31500),
            recipe_job_level,
            stellar_steady_hand_charges: ssh,
            material_miracle_charges: mm,
            match_source: Default::default(),
            splendorous_good_bonus: splendorous,
            quality_tiers: [31500, 31500, 31500],
            utility_weights: Default::default(),
        };

        let mut st = SimState::initial(&recipe, &crafter);
        let mut cs_st = ExpertState::initial(&cs_spec);

        for _ in 0..45 {
            if st.is_terminal(&recipe) {
                assert!(cs_st.is_terminal(&cs_spec));
                break;
            }

            let mut core_legal = Vec::new();
            for &act in &Action::ALL {
                let Some(cs_act) = to_craft_sim_action(act) else {
                    continue;
                };
                let l1 = SimEngine::is_legal(&st, &recipe, &crafter, act);
                let l2 = ExpertSim::is_legal(&cs_st, &cs_spec, cs_act);
                assert_eq!(l1, l2, "legality mismatch for {act:?} at trial={trial} step={}", st.step);
                assert_eq!(SimEngine::cp_cost(&st, act), ExpertSim::cp_cost(&cs_st, cs_act));
                assert_eq!(
                    SimEngine::durability_cost(&st, act),
                    ExpertSim::durability_cost(&cs_st, cs_act)
                );
                assert_eq!(
                    SimEngine::success_rate(&st, act),
                    ExpertSim::success_rate(&cs_st, cs_act)
                );
                assert_eq!(
                    SimEngine::progress_gain(&st, &crafter, act),
                    ExpertSim::progress_gain(&cs_st, &cs_spec, cs_act)
                );
                assert_eq!(
                    SimEngine::quality_gain(&st, &recipe, &crafter, act),
                    ExpertSim::quality_gain(&cs_st, &cs_spec, cs_act)
                );
                if l1 {
                    core_legal.push((act, cs_act));
                }
            }
            if core_legal.is_empty() {
                break;
            }

            let pick = (rng.next_u64() as usize) % core_legal.len();
            let (act, cs_act) = core_legal[pick];
            let rate = SimEngine::success_rate(&st, act);
            let succeeded = if rate >= 100 {
                true
            } else {
                (rng.next_u64() % 100) < u64::from(rate)
            };
            let u_cond = rng.next_f32();
            let next_cond = if act == Action::CarefulObservation {
                recipe.condition_model.sample_fresh(u_cond)
            } else {
                recipe.condition_model.sample_next(st.condition, u_cond)
            };
            let cs_next_cond = if act == Action::CarefulObservation {
                cs_spec.conditions.sample_fresh(u_cond)
            } else {
                cs_spec.conditions.sample_next(cs_st.condition, u_cond)
            };
            assert_eq!(to_craft_sim_cond(next_cond), cs_next_cond);

            let out1 = SimEngine::apply_step(&st, &recipe, &crafter, act, succeeded, next_cond)
                .expect("bench-runner apply_step failed");
            let out2 = ExpertSim::apply_step(&cs_st, &cs_spec, cs_act, succeeded, cs_next_cond)
                .expect("craft-sim apply_step failed");

            assert_eq!(out1.cp_cost, out2.cp_cost);
            assert_eq!(out1.durability_cost, out2.durability_cost);
            assert_eq!(out1.progress_gain, out2.progress_gain);
            assert_eq!(out1.quality_gain, out2.quality_gain);

            st = out1.next_state;
            cs_st = out2.next_state;

            assert_eq!(st.step, cs_st.step);
            assert_eq!(st.durability, cs_st.durability);
            assert_eq!(st.progress, cs_st.progress);
            assert_eq!(st.quality, cs_st.quality);
            assert_eq!(st.cp, cs_st.cp);
            assert_eq!(to_craft_sim_cond(st.condition), cs_st.condition);
            assert_eq!(st.steady_hand_left, cs_st.steady_hand_left);
            assert_eq!(st.steady_hand_charges, cs_st.steady_hand_charges);
            assert_eq!(st.material_miracle_left, cs_st.material_miracle_left);
            assert_eq!(st.material_miracle_charges, cs_st.material_miracle_charges);
            assert_eq!(st.buffs.inner_quiet, cs_st.buffs.inner_quiet);
            assert_eq!(st.buffs.waste_not, cs_st.buffs.waste_not);
            assert_eq!(st.buffs.innovation, cs_st.buffs.innovation);
            assert_eq!(st.buffs.veneration, cs_st.buffs.veneration);
            assert_eq!(st.buffs.great_strides, cs_st.buffs.great_strides);
            assert_eq!(st.buffs.muscle_memory, cs_st.buffs.muscle_memory);
            assert_eq!(st.buffs.manipulation, cs_st.buffs.manipulation);
            assert_eq!(st.buffs.final_appraisal, cs_st.buffs.final_appraisal);
            assert_eq!(st.buffs.expedience, cs_st.buffs.expedience);
            assert_eq!(
                st.buffs.trained_perfection_available,
                cs_st.buffs.trained_perfection_available
            );
            assert_eq!(
                st.buffs.trained_perfection_active,
                cs_st.buffs.trained_perfection_active
            );
            assert_eq!(
                st.buffs.heart_and_soul_available,
                cs_st.buffs.heart_and_soul_available
            );
            assert_eq!(
                st.buffs.heart_and_soul_active,
                cs_st.buffs.heart_and_soul_active
            );
            assert_eq!(
                st.buffs.quick_innovation_available,
                cs_st.buffs.quick_innovation_available
            );
            assert_eq!(
                st.buffs.careful_observation_charges,
                cs_st.buffs.careful_observation_charges
            );
        }
    }
}

#[test]
fn test_differential_zero_error_against_raphael_sim() {
    use raphael_sim::{ActionMask, Condition as RCond, Settings, SimulationState};

    let mut rng = SplitMix64::new(0x1122_3344_5566_7788);
    let test_levels = [20u8, 50, 62, 70, 82, 86, 90, 94, 98, 100];
    let r_conds = [
        (Condition::Normal, RCond::Normal),
        (Condition::Good, RCond::Good),
        (Condition::Excellent, RCond::Excellent),
        (Condition::Poor, RCond::Poor),
    ];

    for (trial, &lv) in test_levels.iter().cycle().take(100).enumerate() {
        let manip = lv >= 65;
        let specialist = lv >= 96 && trial % 2 == 0;
        let ssh = if lv >= 90 && trial % 2 == 0 { 2 } else { 0 };
        let (recipe, crafter) =
            sample_recipe_and_crafter(lv, lv, manip, specialist, false, false, ssh, 0);

        let mut allowed = ActionMask::all();
        if !manip {
            allowed = allowed.remove(raphael_sim::Action::Manipulation);
        }
        if !specialist {
            allowed = allowed
                .remove(raphael_sim::Action::HeartAndSoul)
                .remove(raphael_sim::Action::QuickInnovation);
        }
        allowed = allowed.remove(raphael_sim::Action::TrainedEye);

        let r_settings = Settings {
            max_cp: crafter.max_cp,
            max_durability: recipe.max_durability,
            max_progress: recipe.max_progress as u16,
            max_quality: recipe.max_quality as u16,
            base_progress: crafter.base_progress as u16,
            base_quality: crafter.base_quality as u16,
            job_level: lv,
            allowed_actions: allowed,
            adversarial: false,
            backload_progress: false,
            stellar_steady_hand_charges: ssh,
        };

        let mut st = SimState::initial(&recipe, &crafter);
        let mut rst = SimulationState::new(&r_settings);

        for _ in 0..35 {
            if st.is_terminal(&recipe) {
                assert!(rst.is_final(&r_settings));
                break;
            }

            let cond_idx = (rng.next_u64() as usize) % r_conds.len();
            let (cond, rcond) = r_conds[cond_idx];
            st.condition = cond;

            let mut candidates = Vec::new();
            for &act in &Action::ALL {
                let Some(ract) = to_raphael_action(act) else {
                    continue;
                };
                if let Ok(next_r) = rst.use_action(ract, rcond, &r_settings) {
                    assert!(
                        SimEngine::is_legal(&st, &recipe, &crafter, act),
                        "bench-runner rejected raphael-legal {act:?} at lv={lv} step={}",
                        st.step
                    );
                    candidates.push((act, next_r));
                }
            }
            if candidates.is_empty() {
                break;
            }

            let pick = (rng.next_u64() as usize) % candidates.len();
            let (act, next_r) = candidates[pick];
            let out = SimEngine::apply_step(&st, &recipe, &crafter, act, true, Condition::Normal)
                .expect("apply_step failed");
            st = out.next_state;
            rst = next_r;

            assert_eq!(st.progress, u32::from(rst.progress).min(recipe.max_progress));
            assert_eq!(st.quality, u32::from(rst.quality).min(recipe.max_quality));
            assert_eq!(st.durability, rst.durability);
            assert_eq!(st.cp, rst.cp);
            if !st.is_terminal(&recipe) {
                assert_eq!(st.buffs.inner_quiet, rst.effects.inner_quiet());
                assert_eq!(st.buffs.waste_not, rst.effects.waste_not());
                assert_eq!(st.buffs.innovation, rst.effects.innovation());
                assert_eq!(st.buffs.veneration, rst.effects.veneration());
                assert_eq!(st.buffs.great_strides, rst.effects.great_strides());
                assert_eq!(st.buffs.muscle_memory, rst.effects.muscle_memory());
                assert_eq!(st.buffs.manipulation, rst.effects.manipulation());
                assert_eq!(st.buffs.expedience, rst.effects.expedience());
                assert_eq!(st.steady_hand_left, rst.effects.stellar_steady_hand());
                assert_eq!(
                    st.buffs.trained_perfection_active,
                    rst.effects.trained_perfection_active()
                );
                assert_eq!(
                    st.buffs.heart_and_soul_active,
                    rst.effects.heart_and_soul_active()
                );
            }
        }
    }
}

#[test]
fn test_observable_robust_distribution_and_hq_table_match_craft_sim() {
    use craft_sim::sim::{CalibratedOrbModel, ConditionWeights};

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
    let cs_weights = ConditionWeights::calibrated_from_conditions_flag(
        1523,
        100,
        776,
        &CalibratedOrbModel::cn_live_755(),
    );

    for cond in Condition::ALL {
        let d1: HashMap<_, _> = model
            .next_distribution(cond)
            .into_iter()
            .map(|(c, p)| (to_craft_sim_cond(c), p))
            .collect();
        let d2: HashMap<_, _> = cs_weights
            .next_distribution(to_craft_sim_cond(cond))
            .into_iter()
            .collect();
        assert_eq!(d1.len(), d2.len(), "dist len mismatch for {cond:?}");
        for (c, p1) in d1 {
            let p2 = d2.get(&c).copied().unwrap_or(0.0);
            assert!(
                (p1 - p2).abs() < 1e-5,
                "next_distribution mismatch for {cond:?} -> {c:?}: {p1} vs {p2}"
            );
        }
    }

    for q in 0..=1000 {
        let p1 = ff14_hq_prob(q, 1000);
        let p2 = f64::from(craft_sim::utility::ff14_hq_prob(q, 1000));
        assert!((p1 - p2).abs() < 1e-6, "HQ prob mismatch at {q}/1000");
    }
}

#[test]
fn test_differential_zero_error_material_miracle_against_craft_sim() {
    use craft_sim::sim::{
        CalibratedOrbModel, ConditionWeights, ExpertRecipeSpec, ExpertSim, ExpertState,
    };

    let mut rng = SplitMix64::new(0xABCD_1234_5678_9EF0);
    for trial in 0..40usize {
        let lv = if trial % 2 == 0 { 100u8 } else { 90u8 };
        let (mut recipe, crafter) =
            sample_recipe_and_crafter(lv, lv, true, trial % 2 == 0, true, false, 0, 2);
        let mut probs = BTreeMap::new();
        probs.insert("Normal".to_string(), 0.25);
        probs.insert("Good".to_string(), 0.15);
        probs.insert("Centered".to_string(), 0.15);
        probs.insert("Sturdy".to_string(), 0.15);
        probs.insert("Pliant".to_string(), 0.15);
        probs.insert("Malleable".to_string(), 0.15);
        recipe.conditions_flag = 1011;
        recipe.condition_model = ConditionModel::from_dataset_spec("iid", &probs, lv, 776);

        let cs_spec = ExpertRecipeSpec {
            name_cn: "mm_diff_test".to_string(),
            recipe_level: recipe.recipe_level,
            max_progress: recipe.max_progress,
            max_quality: recipe.max_quality,
            max_durability: recipe.max_durability,
            base_progress: crafter.base_progress,
            base_quality: crafter.base_quality,
            req_craftsmanship: 0,
            job_level: crafter.level,
            max_cp: crafter.max_cp,
            is_expert: true,
            is_collectable: recipe.is_collectable,
            manipulation_unlocked: crafter.manipulation,
            specialist: crafter.specialist,
            conditions: ConditionWeights::calibrated_from_conditions_flag(
                1011,
                lv,
                776,
                &CalibratedOrbModel::cn_live_755(),
            ),
            recipe_id: Some(38247),
            target_quality: Some(31500),
            recipe_job_level: lv,
            stellar_steady_hand_charges: 0,
            material_miracle_charges: 2,
            match_source: Default::default(),
            splendorous_good_bonus: false,
            quality_tiers: [31500, 31500, 31500],
            utility_weights: Default::default(),
        };

        let mut st = SimState::initial(&recipe, &crafter);
        let mut cs_st = ExpertState::initial(&cs_spec);

        for _ in 0..45 {
            if st.is_terminal(&recipe) {
                assert!(cs_st.is_terminal(&cs_spec));
                break;
            }
            let mut legal = Vec::new();
            for &act in &Action::ALL {
                let Some(cs_act) = to_craft_sim_action(act) else {
                    continue;
                };
                let l1 = SimEngine::is_legal(&st, &recipe, &crafter, act);
                let l2 = ExpertSim::is_legal(&cs_st, &cs_spec, cs_act);
                assert_eq!(l1, l2, "mm legality mismatch for {act:?} trial={trial}");
                if l1 {
                    legal.push((act, cs_act));
                }
            }
            if legal.is_empty() {
                break;
            }
            // Bias towards MaterialMiracle when available so we exercise its timer & expiry.
            let (act, cs_act) = if let Some(&pair) = legal.iter().find(|(a, _)| *a == Action::MaterialMiracle)
                && rng.next_u64().is_multiple_of(4)
            {
                pair
            } else {
                legal[(rng.next_u64() as usize) % legal.len()]
            };
            let rate = SimEngine::success_rate(&st, act);
            let succeeded = if rate >= 100 {
                true
            } else {
                (rng.next_u64() % 100) < u64::from(rate)
            };
            let u_cond = rng.next_f32();
            let next_cond = if act == Action::MaterialMiracle || st.material_miracle_left > 0 {
                ConditionModel::sample_material_miracle(u_cond)
            } else if act == Action::CarefulObservation {
                recipe.condition_model.sample_fresh(u_cond)
            } else {
                recipe.condition_model.sample_next(st.condition, u_cond)
            };
            let cs_next_cond = to_craft_sim_cond(next_cond);

            let out1 = SimEngine::apply_step(&st, &recipe, &crafter, act, succeeded, next_cond)
                .expect("bench-runner apply_step failed");
            let out2 = ExpertSim::apply_step(&cs_st, &cs_spec, cs_act, succeeded, cs_next_cond)
                .expect("craft-sim apply_step failed");
            st = out1.next_state;
            cs_st = out2.next_state;

            assert_eq!(st.step, cs_st.step);
            assert_eq!(st.durability, cs_st.durability);
            assert_eq!(st.progress, cs_st.progress);
            assert_eq!(st.quality, cs_st.quality);
            assert_eq!(st.cp, cs_st.cp);
            assert_eq!(to_craft_sim_cond(st.condition), cs_st.condition);
            assert_eq!(st.material_miracle_left, cs_st.material_miracle_left);
            assert_eq!(st.material_miracle_charges, cs_st.material_miracle_charges);
            assert_eq!(st.buffs.final_appraisal, cs_st.buffs.final_appraisal);
        }
    }
}
