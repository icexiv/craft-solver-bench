use std::collections::HashMap;

use craft_sim::{
    CalibratedOrbModel, ConditionWeights, CraftCondition, CrafterProfile, ExpertBuffs,
    ExpertRecipeSpec, ExpertState, OrbTransitionModel, RecipeMatchSource, STANDARD_CONDITIONS_FLAG,
    UtilityWeights, infer_utility_profile, resolve_condition_weights,
};

use crate::protocol::{
    CaseSpec, GradeThresholdsInput, RecipeInput, StepStateInput, parse_combo, parse_condition,
};

#[derive(Debug, Clone)]
pub struct MappedEpisode {
    pub profile: CrafterProfile,
    pub spec: ExpertRecipeSpec,
}

pub fn check_and_map_case(case: &CaseSpec) -> Result<MappedEpisode, String> {
    let crafter = &case.crafter;
    let recipe = &case.recipe;

    if crafter.level < 1 || crafter.level > 100 {
        return Err(format!("unsupported_crafter_level_{}", crafter.level));
    }
    let recipe_job_level = if recipe.class_job_level == 0 {
        crafter.level
    } else {
        recipe.class_job_level
    };
    if !(1..=100).contains(&recipe_job_level) {
        return Err(format!("unsupported_recipe_level_{}", recipe_job_level));
    }
    if recipe.max_progress == 0 {
        return Err("invalid_recipe_max_progress_zero".to_string());
    }
    if recipe.max_durability == 0 {
        return Err("invalid_recipe_max_durability_zero".to_string());
    }

    let manipulation = crafter.manipulation.unwrap_or(crafter.level >= 65);
    let mut profile = CrafterProfile {
        level: crafter.level,
        craftsmanship: crafter.craftsmanship,
        control: crafter.control,
        cp: crafter.max_cp,
        manipulation,
        heart_and_soul: false,
        quick_innovation: false,
        food: None,
        potion: None,
        splendorous_good_bonus: crafter.splendorous_good_bonus,
    };
    profile.set_specialist(crafter.specialist);

    let (computed_bp, computed_bq) = ExpertRecipeSpec::compute_base_efficiency(
        profile.craftsmanship,
        profile.control,
        profile.level,
        recipe_job_level,
        recipe.progress_divider.max(1),
        recipe.quality_divider.max(1),
        recipe.progress_modifier,
        recipe.quality_modifier,
    );
    let base_progress = crafter.base_progress.filter(|&v| v > 0).unwrap_or(computed_bp);
    let base_quality = crafter.base_quality.filter(|&v| v > 0).unwrap_or(computed_bq);

    let steady_hand_charges = resolve_steady_hand_charges(recipe);
    let material_miracle_charges = resolve_material_miracle_charges(recipe);
    let conditions = build_condition_weights(recipe, profile.level);
    let (target_quality, quality_tiers, utility_weights) = build_utility_profile(recipe);

    let name_cn = case
        .name_zh
        .clone()
        .or_else(|| case.name_en.clone())
        .unwrap_or_else(|| {
            if case.id.is_empty() {
                "benchmark_recipe".to_string()
            } else {
                case.id.clone()
            }
        });

    let spec = ExpertRecipeSpec {
        name_cn,
        recipe_level: recipe.recipe_level.max(1),
        max_progress: recipe.max_progress,
        max_quality: recipe.max_quality,
        max_durability: recipe.max_durability,
        base_progress,
        base_quality,
        req_craftsmanship: recipe.required_craftsmanship,
        job_level: profile.level,
        max_cp: profile.cp,
        is_expert: recipe.is_expert,
        manipulation_unlocked: profile.manipulation,
        specialist: profile.is_specialist(),
        conditions,
        recipe_id: case.recipe_id,
        target_quality,
        recipe_job_level,
        stellar_steady_hand_charges: steady_hand_charges,
        material_miracle_charges,
        match_source: RecipeMatchSource::ManualPreset,
        splendorous_good_bonus: profile.splendorous_good_bonus,
        quality_tiers,
        utility_weights,
    };

    Ok(MappedEpisode { profile, spec })
}

fn resolve_steady_hand_charges(recipe: &RecipeInput) -> u8 {
    if recipe.stellar_steady_hand_charges > 0 {
        return recipe.stellar_steady_hand_charges;
    }
    for da in &recipe.duty_actions {
        if da.action_id == 46843 {
            return da.charges;
        }
        if let Some(ref name) = da.name_en {
            let norm: String = name
                .chars()
                .filter(|c| c.is_ascii_alphanumeric())
                .map(|c| c.to_ascii_lowercase())
                .collect();
            if norm == "stellarsteadyhand" {
                return da.charges;
            }
        }
    }
    0
}

fn resolve_material_miracle_charges(recipe: &RecipeInput) -> u8 {
    if recipe.material_miracle_charges > 0 {
        return recipe.material_miracle_charges;
    }
    for da in &recipe.duty_actions {
        if da.action_id == 41269 {
            return da.charges;
        }
        if let Some(ref name) = da.name_en {
            let norm: String = name
                .chars()
                .filter(|c| c.is_ascii_alphanumeric())
                .map(|c| c.to_ascii_lowercase())
                .collect();
            if norm == "materialmiracle" {
                return da.charges;
            }
        }
    }
    0
}

fn build_utility_profile(recipe: &RecipeInput) -> (Option<u32>, [u32; 3], UtilityWeights) {
    let max_q = recipe.max_quality;
    if max_q == 0 {
        return (None, [0, 0, 0], UtilityWeights::pure_completion());
    }

    let can_hq = recipe.can_hq.unwrap_or(!recipe.is_expert && !recipe.is_collectable);
    let min_q = recipe.min_quality.unwrap_or(0).min(max_q);
    let req_q = recipe.required_quality.unwrap_or(0).min(max_q);
    let raw_target_q = recipe.target_quality.unwrap_or(0).min(max_q);

    // Pure completion recipe: cannot HQ, not expert, not collectable/cosmic, no quality threshold
    if !can_hq
        && !recipe.is_expert
        && !recipe.is_collectable
        && !recipe.is_cosmic
        && min_q == 0
        && req_q == 0
        && raw_target_q == 0
    {
        return (None, [0, 0, 0], UtilityWeights::pure_completion());
    }

    // Extract explicit 3-tier array if present in grade_thresholds
    let explicit_tiers: Option<[u32; 3]> = match &recipe.grade_thresholds {
        Some(GradeThresholdsInput::Array(arr)) => normalize_tiers(arr, max_q),
        Some(GradeThresholdsInput::Object {
            quality_tiers: Some(arr),
            ..
        }) => normalize_tiers(arr, max_q),
        Some(GradeThresholdsInput::Object {
            min_quality: Some(mn),
            target_quality: Some(tg),
            ..
        }) if *mn > 0 && *tg >= *mn => {
            let q1 = (*mn).min(max_q);
            let q3 = (*tg).min(max_q);
            let q2 = if q1 == q3 { q3 } else { (q1 + q3) / 2 };
            Some([q1, q2, q3])
        }
        _ => None,
    };

    if let Some(tiers) = explicit_tiers {
        if tiers[2] == 0 {
            return (None, [0, 0, 0], UtilityWeights::pure_completion());
        }
        if tiers[0] < tiers[2] {
            // Distinct multi-tier collectable / Ishgard / Cosmic scoring
            return (
                Some(tiers[2]),
                tiers,
                UtilityWeights::multi_tier(0.25, 0.30, 0.45),
            );
        }
        // All tiers equal (e.g. hard threshold [31500, 31500, 31500])
        if recipe.is_expert || req_q > 0 || !can_hq || min_q > 0 {
            return (Some(tiers[2]), tiers, UtilityWeights::hard_threshold());
        }
        // Normal HQ recipe with [max_q, max_q, max_q]
        return (
            None,
            [max_q, max_q, max_q],
            UtilityWeights::hq_with_full_bonus(0.25),
        );
    }

    if recipe.is_collectable || recipe.is_cosmic {
        let q3 = if raw_target_q > 0 {
            raw_target_q
        } else if req_q > 0 {
            req_q
        } else {
            max_q
        };
        if min_q > 0 && min_q == q3 && (recipe.is_expert || req_q > 0) {
            return (Some(q3), [q3, q3, q3], UtilityWeights::hard_threshold());
        }
        if min_q > 0 && min_q < q3 {
            let q2 = (min_q + q3) / 2;
            return (
                Some(q3),
                [min_q, q2, q3],
                UtilityWeights::multi_tier(0.25, 0.30, 0.45),
            );
        }
        let (tiers, weights) = infer_utility_profile(
            max_q,
            Some(q3),
            recipe.is_expert,
            recipe.is_collectable,
            recipe.is_cosmic,
        );
        return (Some(q3), tiers, weights);
    }

    if recipe.is_expert || req_q > 0 || (!can_hq && raw_target_q > 0) || min_q > 0 {
        let qt = if raw_target_q > 0 {
            raw_target_q
        } else if req_q > 0 {
            req_q
        } else if min_q > 0 {
            min_q
        } else {
            max_q
        };
        return (Some(qt), [qt, qt, qt], UtilityWeights::hard_threshold());
    }

    // Standard HQ recipe
    (
        None,
        [max_q, max_q, max_q],
        UtilityWeights::hq_with_full_bonus(0.25),
    )
}

fn normalize_tiers(arr: &[u32], max_q: u32) -> Option<[u32; 3]> {
    match arr.len() {
        0 => None,
        1 => {
            let q = arr[0].min(max_q);
            Some([q, q, q])
        }
        2 => {
            let q1 = arr[0].min(max_q);
            let q3 = arr[1].min(max_q).max(q1);
            let q2 = (q1 + q3) / 2;
            Some([q1, q2, q3])
        }
        _ => {
            let q1 = arr[0].min(max_q);
            let q2 = arr[1].min(max_q).max(q1);
            let q3 = arr[2].min(max_q).max(q2);
            Some([q1, q2, q3])
        }
    }
}

fn parse_probs_map(raw: &HashMap<String, f32>) -> (Vec<(CraftCondition, f32)>, Option<f32>) {
    let mut cond_map: [f32; 10] = [0.0; 10];
    let mut robust_prob: Option<f32> = None;

    for (k, &v) in raw {
        if !v.is_finite() || v <= 0.0 {
            continue;
        }
        let norm: String = k
            .chars()
            .filter(|c| c.is_ascii_alphanumeric())
            .map(|c| c.to_ascii_lowercase())
            .collect();
        if norm == "robust" {
            *robust_prob.get_or_insert(0.0) += v;
            continue;
        }
        if let Some(cond) = parse_condition(k) {
            if cond == CraftCondition::Poor {
                // Poor is deterministically triggered after Excellent; never drawn directly.
                continue;
            }
            let idx = craft_rl::condition_index(cond);
            cond_map[idx] += v;
        }
    }

    let mut entries = Vec::new();
    for &cond in &CraftCondition::ALL {
        let w = cond_map[craft_rl::condition_index(cond)];
        if w > 0.0 {
            entries.push((cond, w));
        }
    }
    (entries, robust_prob)
}

pub fn build_condition_weights(recipe: &RecipeInput, job_level: u8) -> ConditionWeights {
    let model_norm = recipe.condition_model.as_deref().map(|s| {
        s.chars()
            .filter(|c| c.is_ascii_alphanumeric() || *c == '_')
            .map(|c| c.to_ascii_lowercase())
            .collect::<String>()
    });

    let (entries, robust_prob) = parse_probs_map(&recipe.condition_probs);
    let source_flag = recipe.conditions_flag;

    match model_norm.as_deref() {
        Some("deterministic_normal" | "deterministic" | "normal_only") => ConditionWeights {
            entries: vec![(CraftCondition::Normal, 1.0)],
            transition_model: OrbTransitionModel::LegacyIid,
            source_flag,
        },
        Some("standard_markov" | "standard") => {
            if !entries.is_empty() {
                let p_n = entries
                    .iter()
                    .find(|(c, _)| *c == CraftCondition::Normal)
                    .map(|(_, w)| *w)
                    .unwrap_or(0.0);
                let p_g = entries
                    .iter()
                    .find(|(c, _)| *c == CraftCondition::Good)
                    .map(|(_, w)| *w)
                    .unwrap_or(0.0);
                let p_e = entries
                    .iter()
                    .find(|(c, _)| *c == CraftCondition::Excellent)
                    .map(|(_, w)| *w)
                    .unwrap_or(0.0);
                let s = p_n + p_g + p_e;
                if s > 1e-6 {
                    let pn = p_n / s;
                    let pg = p_g / s;
                    let pe = p_e / s;
                    let marg_denom = 1.0 + pg + pe;
                    let mut marg = Vec::with_capacity(3);
                    marg.push((CraftCondition::Normal, 1.0 / marg_denom));
                    if pg > 0.0 {
                        marg.push((CraftCondition::Good, pg / marg_denom));
                    }
                    if pe > 0.0 {
                        marg.push((CraftCondition::Excellent, pe / marg_denom));
                    }
                    let mut from_normal = Vec::with_capacity(3);
                    if pn > 0.0 {
                        from_normal.push((CraftCondition::Normal, pn));
                    }
                    if pg > 0.0 {
                        from_normal.push((CraftCondition::Good, pg));
                    }
                    if pe > 0.0 {
                        from_normal.push((CraftCondition::Excellent, pe));
                    }
                    if from_normal.is_empty() {
                        from_normal.push((CraftCondition::Normal, 1.0));
                    }
                    let mut cw = ConditionWeights {
                        entries: marg,
                        transition_model: OrbTransitionModel::StandardMarkov { from_normal },
                        source_flag: source_flag.or(Some(STANDARD_CONDITIONS_FLAG)),
                    };
                    cw.normalize();
                    return cw;
                }
            }
            ConditionWeights::calibrated_standard_for_level(
                job_level,
                recipe.recipe_level,
                &CalibratedOrbModel::cn_live_755(),
            )
        }
        Some("robust_hmm" | "robust_2turn_hmm" | "robust") => {
            if !entries.is_empty() || robust_prob.is_some() {
                let p_sturdy = entries
                    .iter()
                    .find(|(c, _)| *c == CraftCondition::Sturdy)
                    .map(|(_, w)| *w)
                    .unwrap_or(0.0);
                let non_sturdy: Vec<(CraftCondition, f32)> = entries
                    .into_iter()
                    .filter(|(c, _)| *c != CraftCondition::Sturdy)
                    .collect();

                if let Some(p_robust) = robust_prob {
                    return ConditionWeights::from_robust_hmm(
                        p_sturdy,
                        p_robust,
                        non_sturdy,
                        source_flag,
                    );
                }

                // Caller specified robust_hmm with marginal observable condition_probs (no explicit "Robust" key):
                // Invert pi_S = (p_S + 2*p_R)/(1 + p_R) to recover fresh (p_S, p_R, fresh_non_sturdy).
                if p_sturdy > 0.0 {
                    let ns_sum: f32 = non_sturdy.iter().map(|(_, w)| *w).sum();
                    let total = (p_sturdy + ns_sum).max(1e-6);
                    let pi_s = (p_sturdy / total).clamp(0.0, 0.99);
                    let flag = source_flag.unwrap_or(0);
                    let has_regular_sturdy = flag == 0 || (flag & (1 << 5)) != 0;
                    let (ps_fresh, pr_fresh) = if has_regular_sturdy {
                        let r = 0.462f32; // CN 7.55 calibrated p_R / (p_S + p_R)
                        let p_tot = (pi_s / (1.0 + r - r * pi_s)).clamp(0.0, 0.99);
                        ((1.0 - r) * p_tot, r * p_tot)
                    } else {
                        let pr = (pi_s / (2.0 - pi_s)).clamp(0.0, 0.99);
                        (0.0, pr)
                    };
                    let scale = (1.0 + pr_fresh) / total;
                    let scaled_ns: Vec<(CraftCondition, f32)> =
                        non_sturdy.into_iter().map(|(c, w)| (c, w * scale)).collect();
                    return ConditionWeights::from_robust_hmm(
                        ps_fresh,
                        pr_fresh,
                        scaled_ns,
                        source_flag,
                    );
                }
            }
            resolve_condition_weights(recipe.recipe_level, job_level, true, source_flag)
        }
        Some("iid" | "legacy_iid" | "expert_markov" | "expert") => {
            if let Some(p_robust) = robust_prob {
                let p_sturdy = entries
                    .iter()
                    .find(|(c, _)| *c == CraftCondition::Sturdy)
                    .map(|(_, w)| *w)
                    .unwrap_or(0.0);
                let non_sturdy: Vec<(CraftCondition, f32)> = entries
                    .into_iter()
                    .filter(|(c, _)| *c != CraftCondition::Sturdy)
                    .collect();
                return ConditionWeights::from_robust_hmm(
                    p_sturdy,
                    p_robust,
                    non_sturdy,
                    source_flag,
                );
            }
            if !entries.is_empty() {
                let mut cw = ConditionWeights::from_entries(entries);
                cw.source_flag = source_flag;
                return cw;
            }
            resolve_condition_weights(recipe.recipe_level, job_level, recipe.is_expert, source_flag)
        }
        _ => {
            if let Some(p_robust) = robust_prob {
                let p_sturdy = entries
                    .iter()
                    .find(|(c, _)| *c == CraftCondition::Sturdy)
                    .map(|(_, w)| *w)
                    .unwrap_or(0.0);
                let non_sturdy: Vec<(CraftCondition, f32)> = entries
                    .into_iter()
                    .filter(|(c, _)| *c != CraftCondition::Sturdy)
                    .collect();
                return ConditionWeights::from_robust_hmm(
                    p_sturdy,
                    p_robust,
                    non_sturdy,
                    source_flag,
                );
            }
            if !entries.is_empty() {
                let mut cw = ConditionWeights::from_entries(entries);
                cw.source_flag = source_flag;
                return cw;
            }
            resolve_condition_weights(recipe.recipe_level, job_level, recipe.is_expert, source_flag)
        }
    }
}

pub fn map_step_state(input: &StepStateInput) -> Result<ExpertState, String> {
    let condition = parse_condition(&input.condition)
        .ok_or_else(|| format!("unknown_condition: {}", input.condition))?;
    let combo = parse_combo(
        input.buffs.combo.as_deref(),
        input.previous_action.as_deref(),
    );

    // Strictly observable state only (zero hidden-state peeking).
    let sturdy_streak = if condition == CraftCondition::Sturdy {
        input.sturdy_streak
    } else {
        0
    };

    Ok(ExpertState {
        step: input.step.max(1),
        durability: input.durability,
        progress: input.progress,
        quality: input.quality,
        cp: input.cp,
        condition,
        buffs: ExpertBuffs {
            inner_quiet: input.buffs.inner_quiet.min(10),
            waste_not: input.buffs.waste_not,
            innovation: input.buffs.innovation,
            veneration: input.buffs.veneration,
            great_strides: input.buffs.great_strides,
            muscle_memory: input.buffs.muscle_memory,
            manipulation: input.buffs.manipulation,
            final_appraisal: input.buffs.final_appraisal,
            combo,
            expedience: input.buffs.expedience,
            trained_perfection_available: input.buffs.trained_perfection_available,
            trained_perfection_active: input.buffs.trained_perfection_active,
            heart_and_soul_available: input.buffs.heart_and_soul_available,
            heart_and_soul_active: input.buffs.heart_and_soul_active,
            quick_innovation_available: input.buffs.quick_innovation_available,
            careful_observation_charges: input.buffs.careful_observation_charges,
        },
        steady_hand_left: input.steady_hand_left,
        steady_hand_charges: input.steady_hand_charges,
        sturdy_streak,
        material_miracle_left: input.material_miracle_left,
        material_miracle_charges: input.material_miracle_charges,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::protocol::{CrafterInput, DutyActionInput, GradeThresholdsInput, StepBuffsInput};
    use craft_sim::{ExpertAction, ExpertSim};

    fn sample_case_waterway() -> CaseSpec {
        let mut probs = HashMap::new();
        probs.insert("Normal".to_string(), 0.1835);
        probs.insert("Good".to_string(), 0.1331);
        probs.insert("Centered".to_string(), 0.1341);
        probs.insert("Sturdy".to_string(), 0.1074);
        probs.insert("Pliant".to_string(), 0.1458);
        probs.insert("Malleable".to_string(), 0.0945);
        probs.insert("Primed".to_string(), 0.1092);
        probs.insert("Robust".to_string(), 0.0924);

        CaseSpec {
            id: "p755_expert_waterway_part".to_string(),
            recipe_id: Some(38251),
            name_zh: Some("损毁的水道部件".to_string()),
            name_en: Some("Crumbling Aqueduct Part".to_string()),
            patch: Some("7.55".to_string()),
            expansion: Some("7.x".to_string()),
            category: Some("expert_aqueduct".to_string()),
            recipe: RecipeInput {
                job: Some("CRP".to_string()),
                recipe_level: 776,
                class_job_level: 100,
                stars: 5,
                max_progress: 11250,
                max_quality: 31520,
                target_quality: Some(31500),
                min_quality: Some(31500),
                required_quality: Some(31500),
                grade_thresholds: Some(GradeThresholdsInput::Array(vec![31500, 31500, 31500])),
                initial_quality: 0,
                max_durability: 60,
                progress_divider: 180,
                quality_divider: 180,
                progress_modifier: 100,
                quality_modifier: 100,
                required_craftsmanship: 5620,
                is_expert: true,
                is_collectable: false,
                is_cosmic: false,
                can_hq: Some(false),
                conditions_flag: Some(1523),
                condition_model: Some("robust_hmm".to_string()),
                condition_probs: probs,
                stellar_steady_hand_charges: 0,
                material_miracle_charges: 0,
                duty_actions: Vec::new(),
            },
            crafter: CrafterInput {
                profile_name: Some("era_bis".to_string()),
                level: 100,
                craftsmanship: 5855,
                control: 5424,
                max_cp: 776,
                manipulation: Some(true),
                specialist: true,
                splendorous_good_bonus: false,
                base_progress: Some(324),
                base_quality: Some(344),
            },
            max_steps: Some(80),
        }
    }

    #[test]
    fn maps_robust_hmm_and_hard_threshold_accurately() {
        let case = sample_case_waterway();
        let mapped = check_and_map_case(&case).expect("valid waterway case");
        assert_eq!(mapped.spec.base_progress, 324);
        assert_eq!(mapped.spec.base_quality, 344);
        assert_eq!(mapped.spec.recipe_job_level, 100);
        assert_eq!(mapped.spec.material_miracle_charges, 0);
        assert_eq!(mapped.spec.quality_tiers, [31500, 31500, 31500]);
        assert_eq!(mapped.spec.utility_weights, UtilityWeights::hard_threshold());
        assert!(mapped.spec.conditions.tracks_sturdy_streak());
        let b1 = mapped
            .spec
            .conditions
            .robust_belief_given_streak(CraftCondition::Sturdy, 1);
        assert!(b1 > 0.40 && b1 < 0.55, "unexpected b(1) = {b1}");
    }

    #[test]
    fn maps_trained_eye_lv100_and_material_miracle_and_final_appraisal() {
        let mut case = sample_case_waterway();
        case.recipe.is_expert = false;
        case.recipe.class_job_level = 90;
        case.recipe.recipe_level = 640;
        case.recipe.can_hq = Some(true);
        case.recipe.duty_actions = vec![DutyActionInput {
            action_id: 41269,
            name_en: Some("Material Miracle".to_string()),
            charges: 4,
        }];
        let mapped = check_and_map_case(&case).expect("valid lv100 case");
        assert_eq!(mapped.spec.recipe_job_level, 90);
        assert_eq!(mapped.spec.material_miracle_charges, 4);

        let init = ExpertState::initial(&mapped.spec);
        let legal = ExpertSim::legal_actions(&init, &mapped.spec);
        assert!(legal.contains(&ExpertAction::TrainedEye));
        assert!(legal.contains(&ExpertAction::MaterialMiracle));
        assert!(legal.contains(&ExpertAction::FinalAppraisal));

        // Direct field takes precedence over duty_actions
        case.recipe.material_miracle_charges = 2;
        let mapped2 = check_and_map_case(&case).unwrap();
        assert_eq!(mapped2.spec.material_miracle_charges, 2);
    }

    #[test]
    fn maps_all_four_condition_models() {
        let mut case = sample_case_waterway();

        // deterministic_normal
        case.recipe.condition_model = Some("deterministic_normal".to_string());
        let det = check_and_map_case(&case).unwrap();
        assert_eq!(
            det.spec.conditions.next_distribution(CraftCondition::Normal),
            vec![(CraftCondition::Normal, 1.0)]
        );

        // standard_markov
        case.recipe.condition_model = Some("standard_markov".to_string());
        case.recipe.condition_probs = HashMap::from([
            ("Normal".to_string(), 0.76),
            ("Good".to_string(), 0.20),
            ("Excellent".to_string(), 0.04),
        ]);
        let std_m = check_and_map_case(&case).unwrap();
        assert!(matches!(
            std_m.spec.conditions.transition_model,
            OrbTransitionModel::StandardMarkov { .. }
        ));
        assert_eq!(
            std_m.spec.conditions.next_distribution(CraftCondition::Good),
            vec![(CraftCondition::Normal, 1.0)]
        );

        // iid
        case.recipe.condition_model = Some("iid".to_string());
        case.recipe.condition_probs = HashMap::from([
            ("Normal".to_string(), 0.5),
            ("Good".to_string(), 0.25),
            ("GoodOmen".to_string(), 0.25),
        ]);
        let iid = check_and_map_case(&case).unwrap();
        assert!(matches!(
            iid.spec.conditions.transition_model,
            OrbTransitionModel::LegacyIid
        ));
        assert_eq!(
            iid.spec
                .conditions
                .next_distribution(CraftCondition::GoodOmen),
            vec![(CraftCondition::Good, 1.0)]
        );
    }

    #[test]
    fn maps_step_state_sturdy_streak_steady_hand_material_miracle_and_final_appraisal() {
        let st_in = StepStateInput {
            step: 4,
            durability: 45,
            progress: 1200,
            quality: 3400,
            cp: 610,
            condition: "Sturdy".to_string(),
            sturdy_streak: 2,
            steady_hand_left: 3,
            steady_hand_charges: 1,
            material_miracle_left: 42,
            material_miracle_charges: 3,
            previous_action: Some("BasicTouch".to_string()),
            buffs: StepBuffsInput {
                inner_quiet: 3,
                final_appraisal: 5,
                combo: Some("BasicTouch".to_string()),
                ..StepBuffsInput::default()
            },
        };
        let st = map_step_state(&st_in).unwrap();
        assert_eq!(st.condition, CraftCondition::Sturdy);
        assert_eq!(st.sturdy_streak, 2);
        assert_eq!(st.steady_hand_left, 3);
        assert_eq!(st.steady_hand_charges, 1);
        assert_eq!(st.material_miracle_left, 42);
        assert_eq!(st.material_miracle_charges, 3);
        assert_eq!(st.buffs.final_appraisal, 5);
        assert_eq!(st.buffs.combo, craft_sim::ExpertCombo::BasicTouch);
    }

    #[test]
    fn rejects_out_of_range_crafter_levels() {
        let mut case = sample_case_waterway();
        case.crafter.level = 0;
        assert!(check_and_map_case(&case).is_err());
        case.crafter.level = 101;
        assert!(check_and_map_case(&case).is_err());
        case.crafter.level = 1;
        case.recipe.class_job_level = 1;
        assert!(check_and_map_case(&case).is_ok());
    }
}
