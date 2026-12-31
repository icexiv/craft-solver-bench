using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Text.Json.Serialization;
using Artisan.CraftingLogic;
using Artisan.CraftingLogic.CraftData;
using Artisan.RawInformation.Character;

namespace ArtisanAdapter;

internal static class ProtocolMapping
{
    public const string ArtisanVersion = "5.0.3.0";

    /// <summary>All 38 canonical protocol action names (35 core + 3 extended) from SPEC.md.</summary>
    public static readonly string[] CanonicalSupportedActions =
    [
        // 35 core actions
        "MuscleMemory",
        "Reflect",
        "BasicSynthesis",
        "CarefulSynthesis",
        "Groundwork",
        "RapidSynthesis",
        "IntensiveSynthesis",
        "PrudentSynthesis",
        "BasicTouch",
        "StandardTouch",
        "AdvancedTouch",
        "PrudentTouch",
        "PreparatoryTouch",
        "HastyTouch",
        "DaringTouch",
        "PreciseTouch",
        "RefinedTouch",
        "ByregotsBlessing",
        "TrainedFinesse",
        "DelicateSynthesis",
        "Veneration",
        "Innovation",
        "GreatStrides",
        "Manipulation",
        "WasteNot",
        "WasteNot2",
        "MasterMend",
        "ImmaculateMend",
        "Observe",
        "TricksOfTheTrade",
        "HeartAndSoul",
        "CarefulObservation",
        "TrainedPerfection",
        "QuickInnovation",
        "StellarSteadyHand",
        // 3 extended actions
        "FinalAppraisal",
        "TrainedEye",
        "MaterialMiracle",
    ];

    private static readonly Dictionary<string, Skills> NameToSkill = new(StringComparer.OrdinalIgnoreCase)
    {
        ["MuscleMemory"] = Skills.MuscleMemory,
        ["Reflect"] = Skills.Reflect,
        ["BasicSynthesis"] = Skills.BasicSynthesis,
        ["CarefulSynthesis"] = Skills.CarefulSynthesis,
        ["Groundwork"] = Skills.Groundwork,
        ["Groundwork2"] = Skills.Groundwork,
        ["RapidSynthesis"] = Skills.RapidSynthesis,
        ["IntensiveSynthesis"] = Skills.IntensiveSynthesis,
        ["PrudentSynthesis"] = Skills.PrudentSynthesis,
        ["BasicTouch"] = Skills.BasicTouch,
        ["StandardTouch"] = Skills.StandardTouch,
        ["AdvancedTouch"] = Skills.AdvancedTouch,
        ["PrudentTouch"] = Skills.PrudentTouch,
        ["PreparatoryTouch"] = Skills.PreparatoryTouch,
        ["HastyTouch"] = Skills.HastyTouch,
        ["DaringTouch"] = Skills.DaringTouch,
        ["PreciseTouch"] = Skills.PreciseTouch,
        ["RefinedTouch"] = Skills.RefinedTouch,
        ["ByregotsBlessing"] = Skills.ByregotsBlessing,
        ["byregot_s_blessing"] = Skills.ByregotsBlessing,
        ["TrainedFinesse"] = Skills.TrainedFinesse,
        ["DelicateSynthesis"] = Skills.DelicateSynthesis,
        ["Veneration"] = Skills.Veneration,
        ["Innovation"] = Skills.Innovation,
        ["GreatStrides"] = Skills.GreatStrides,
        ["Manipulation"] = Skills.Manipulation,
        ["WasteNot"] = Skills.WasteNot,
        ["WasteNot2"] = Skills.WasteNot2,
        ["WasteNotII"] = Skills.WasteNot2,
        ["MasterMend"] = Skills.MastersMend,
        ["MastersMend"] = Skills.MastersMend,
        ["ImmaculateMend"] = Skills.ImmaculateMend,
        ["Observe"] = Skills.Observe,
        ["TricksOfTheTrade"] = Skills.TricksOfTrade,
        ["TricksOfTrade"] = Skills.TricksOfTrade,
        ["HeartAndSoul"] = Skills.HeartAndSoul,
        ["CarefulObservation"] = Skills.CarefulObservation,
        ["TrainedPerfection"] = Skills.TrainedPerfection,
        ["QuickInnovation"] = Skills.QuickInnovation,
        ["StellarSteadyHand"] = Skills.SteadyHand,
        ["SteadyHand"] = Skills.SteadyHand,
        ["FinalAppraisal"] = Skills.FinalAppraisal,
        ["TrainedEye"] = Skills.TrainedEye,
        ["MaterialMiracle"] = Skills.MaterialMiracle,
    };

    private static readonly Dictionary<string, Condition> NameToCondition = new(StringComparer.OrdinalIgnoreCase)
    {
        ["Normal"] = Condition.Normal,
        ["Good"] = Condition.Good,
        ["Excellent"] = Condition.Excellent,
        ["Poor"] = Condition.Poor,
        ["Centered"] = Condition.Centered,
        ["Sturdy"] = Condition.Sturdy,
        ["Pliant"] = Condition.Pliant,
        ["Malleable"] = Condition.Malleable,
        ["Primed"] = Condition.Primed,
        ["GoodOmen"] = Condition.GoodOmen,
        ["Robust"] = Condition.Robust,
    };

    private static readonly Dictionary<Skills, string> SkillToProtocolName = BuildSkillToProtocolName();

    private static Dictionary<Skills, string> BuildSkillToProtocolName()
    {
        var map = new Dictionary<Skills, string>();
        foreach (var skill in Enum.GetValues<Skills>())
        {
            if (skill == Skills.None)
                continue;
            map[skill] = skill switch
            {
                Skills.MastersMend => "MasterMend",
                Skills.TricksOfTrade => "TricksOfTheTrade",
                Skills.SteadyHand => "StellarSteadyHand",
                _ => skill.ToString(),
            };
        }
        return map;
    }

    public static Skills ParseAction(string? name)
    {
        if (string.IsNullOrWhiteSpace(name))
            return Skills.None;
        return NameToSkill.TryGetValue(name.Trim(), out var skill) ? skill : Skills.None;
    }

    public static Skills ParseAction(JsonElement el)
    {
        if (el.ValueKind != JsonValueKind.String)
            return Skills.None;
        if (el.ValueEquals("Observe"u8)) return Skills.Observe;
        if (el.ValueEquals("MaterialMiracle"u8)) return Skills.MaterialMiracle;
        if (el.ValueEquals("StellarSteadyHand"u8)) return Skills.SteadyHand;
        if (el.ValueEquals("RapidSynthesis"u8)) return Skills.RapidSynthesis;
        if (el.ValueEquals("HastyTouch"u8)) return Skills.HastyTouch;
        if (el.ValueEquals("DaringTouch"u8)) return Skills.DaringTouch;
        if (el.ValueEquals("BasicTouch"u8)) return Skills.BasicTouch;
        if (el.ValueEquals("StandardTouch"u8)) return Skills.StandardTouch;
        if (el.ValueEquals("AdvancedTouch"u8)) return Skills.AdvancedTouch;
        if (el.ValueEquals("PrudentTouch"u8)) return Skills.PrudentTouch;
        if (el.ValueEquals("PreparatoryTouch"u8)) return Skills.PreparatoryTouch;
        if (el.ValueEquals("PreciseTouch"u8)) return Skills.PreciseTouch;
        if (el.ValueEquals("RefinedTouch"u8)) return Skills.RefinedTouch;
        if (el.ValueEquals("ByregotsBlessing"u8)) return Skills.ByregotsBlessing;
        if (el.ValueEquals("TrainedFinesse"u8)) return Skills.TrainedFinesse;
        if (el.ValueEquals("DelicateSynthesis"u8)) return Skills.DelicateSynthesis;
        if (el.ValueEquals("BasicSynthesis"u8)) return Skills.BasicSynthesis;
        if (el.ValueEquals("CarefulSynthesis"u8)) return Skills.CarefulSynthesis;
        if (el.ValueEquals("Groundwork"u8)) return Skills.Groundwork;
        if (el.ValueEquals("IntensiveSynthesis"u8)) return Skills.IntensiveSynthesis;
        if (el.ValueEquals("PrudentSynthesis"u8)) return Skills.PrudentSynthesis;
        if (el.ValueEquals("MuscleMemory"u8)) return Skills.MuscleMemory;
        if (el.ValueEquals("Reflect"u8)) return Skills.Reflect;
        if (el.ValueEquals("Veneration"u8)) return Skills.Veneration;
        if (el.ValueEquals("Innovation"u8)) return Skills.Innovation;
        if (el.ValueEquals("GreatStrides"u8)) return Skills.GreatStrides;
        if (el.ValueEquals("Manipulation"u8)) return Skills.Manipulation;
        if (el.ValueEquals("WasteNot"u8)) return Skills.WasteNot;
        if (el.ValueEquals("WasteNot2"u8)) return Skills.WasteNot2;
        if (el.ValueEquals("MasterMend"u8)) return Skills.MastersMend;
        if (el.ValueEquals("ImmaculateMend"u8)) return Skills.ImmaculateMend;
        if (el.ValueEquals("TricksOfTheTrade"u8)) return Skills.TricksOfTrade;
        if (el.ValueEquals("HeartAndSoul"u8)) return Skills.HeartAndSoul;
        if (el.ValueEquals("CarefulObservation"u8)) return Skills.CarefulObservation;
        if (el.ValueEquals("TrainedPerfection"u8)) return Skills.TrainedPerfection;
        if (el.ValueEquals("QuickInnovation"u8)) return Skills.QuickInnovation;
        if (el.ValueEquals("FinalAppraisal"u8)) return Skills.FinalAppraisal;
        if (el.ValueEquals("TrainedEye"u8)) return Skills.TrainedEye;
        return ParseAction(el.GetString());
    }

    public static Skills ParseCombo(string? combo)
    {
        if (string.IsNullOrWhiteSpace(combo))
            return Skills.None;
        var span = combo.AsSpan().Trim();
        if (span.Equals("None", StringComparison.OrdinalIgnoreCase))
            return Skills.None;
        if (span.Equals("BasicTouch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("basic_touch", StringComparison.OrdinalIgnoreCase))
            return Skills.BasicTouch;
        if (span.Equals("StandardTouch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("standard_touch", StringComparison.OrdinalIgnoreCase))
            return Skills.StandardTouch;
        if (span.Equals("Observe", StringComparison.OrdinalIgnoreCase))
            return Skills.Observe;
        return Skills.None;
    }

    public static Skills ParseCombo(JsonElement el)
    {
        if (el.ValueKind != JsonValueKind.String || el.ValueEquals("None"u8) || el.ValueEquals(""u8))
            return Skills.None;
        if (el.ValueEquals("BasicTouch"u8)) return Skills.BasicTouch;
        if (el.ValueEquals("StandardTouch"u8)) return Skills.StandardTouch;
        if (el.ValueEquals("Observe"u8)) return Skills.Observe;
        return ParseCombo(el.GetString());
    }

    public static string? ToProtocolAction(Skills skill, StepState step, CraftState craft)
    {
        if (skill == Skills.TouchCombo)
            skill = Simulator.NextTouchCombo(step, craft);
        else if (skill == Skills.TouchComboRefined)
            skill = Simulator.NextTouchComboRefined(step, craft);

        if (skill == Skills.None)
            return null;
        return SkillToProtocolName.TryGetValue(skill, out var name) ? name : skill.ToString();
    }

    public static Condition ParseCondition(string? name)
    {
        if (string.IsNullOrWhiteSpace(name))
            return Condition.Normal;
        return NameToCondition.TryGetValue(name.Trim(), out var c) ? c : Condition.Normal;
    }

    public static Condition ParseCondition(JsonElement el)
    {
        if (el.ValueKind != JsonValueKind.String)
            return Condition.Normal;
        if (el.ValueEquals("Normal"u8)) return Condition.Normal;
        if (el.ValueEquals("Good"u8)) return Condition.Good;
        if (el.ValueEquals("Excellent"u8)) return Condition.Excellent;
        if (el.ValueEquals("Poor"u8)) return Condition.Poor;
        if (el.ValueEquals("Centered"u8)) return Condition.Centered;
        if (el.ValueEquals("Sturdy"u8)) return Condition.Sturdy;
        if (el.ValueEquals("Pliant"u8)) return Condition.Pliant;
        if (el.ValueEquals("Malleable"u8)) return Condition.Malleable;
        if (el.ValueEquals("Primed"u8)) return Condition.Primed;
        if (el.ValueEquals("GoodOmen"u8)) return Condition.GoodOmen;
        if (el.ValueEquals("Robust"u8)) return Condition.Robust;
        return ParseCondition(el.GetString());
    }

    /// <summary>
    /// Explicitly populates an 11-element CraftConditionProbabilities array matching Condition enum indices 0..10
    /// so uncatalogued ConditionFlags never silently degrade to 100% Normal in Artisan's lookahead/simulator.
    /// </summary>
    public static float[] BuildConditionProbabilities(Dictionary<string, double>? conditionProbs, int conditionsFlag, bool isExpert, int statLevel)
    {
        var probs = new float[11];

        if (conditionProbs != null && conditionProbs.Count > 0)
        {
            bool hasNormal = false;
            float nonNormalSum = 0f;
            foreach (var (key, val) in conditionProbs)
            {
                if (!NameToCondition.TryGetValue(key.Trim(), out var cond))
                    continue;
                int idx = (int)cond;
                if (idx < 0 || idx >= probs.Length)
                    continue;
                float p = (float)Math.Clamp(val, 0.0, 1.0);
                probs[idx] = p;
                if (idx == 0)
                    hasNormal = true;
                else
                    nonNormalSum += p;
            }
            if (!hasNormal)
                probs[0] = Math.Max(0f, 1f - nonNormalSum);
            return probs;
        }

        if (!isExpert)
        {
            float pGood = statLevel >= 63 ? 0.25f : 0.20f;
            float pExcellent = 0.04f;
            probs[(int)Condition.Normal] = 1f - pGood - pExcellent;
            probs[(int)Condition.Good] = pGood;
            probs[(int)Condition.Excellent] = pExcellent;
            return probs;
        }

        if (CraftState.ExpertConditionOdds.TryGetValue((ushort)conditionsFlag, out var known) && known.Length == 11)
        {
            Array.Copy(known, probs, 11);
            return probs;
        }

        // Fallback for uncatalogued expert condition masks with no explicit condition_probs:
        // distribute across enabled non-forced bits rather than collapsing to 100% Normal.
        var activeIndices = new List<int>();
        for (int i = 0; i < 11; i++)
        {
            if (i == (int)Condition.Poor)
                continue; // Poor is forced after Excellent, never rolled directly
            if ((conditionsFlag & (1 << i)) != 0)
                activeIndices.Add(i);
        }

        if (activeIndices.Count == 0)
        {
            probs[0] = 1f;
            return probs;
        }

        float uniform = 1f / activeIndices.Count;
        foreach (int idx in activeIndices)
            probs[idx] = uniform;
        return probs;
    }

    public static CraftState BuildCraftState(CaseDto caseDto)
    {
        var r = caseDto.Recipe ?? throw new InvalidOperationException("case.recipe is required");
        var c = caseDto.Crafter ?? throw new InvalidOperationException("case.crafter is required");

        int maxDurability = r.MaxDurability > 0 ? r.MaxDurability : r.Durability;
        int minQ = r.MinQuality;
        int targetQ = r.TargetQuality > 0 ? r.TargetQuality : r.MaxQuality;
        int explicitReqQ = r.RequiredQuality;

        bool isCollectable = r.IsCollectable || r.AlwaysCollectable;
        bool isExpert = r.IsExpert;
        bool isCosmic = r.IsCosmic;
        bool isIshgard = isExpert && (
            string.Equals(caseDto.Category, "expert_ishgard", StringComparison.OrdinalIgnoreCase)
            || (!string.IsNullOrEmpty(caseDto.Id) && caseDto.Id.Contains("ishgard", StringComparison.OrdinalIgnoreCase)));

        int qMin1 = 0, qMin2 = 0, qMin3 = 0;
        int requiredQuality = explicitReqQ;
        int qualityMax = r.MaxQuality;

        if (isCollectable)
        {
            var tiers = ParseGradeThresholds(r.GradeThresholds);
            if (tiers.Count >= 3)
            {
                qMin1 = tiers[0];
                qMin2 = tiers[1];
                qMin3 = tiers[2];
            }
            else if (tiers.Count == 2)
            {
                // Matches Artisan/GameInterop/Crafting.cs:212-216 shift for 2-tier collectables
                qMin1 = tiers[0];
                qMin2 = tiers[0];
                qMin3 = tiers[1];
            }
            else if (tiers.Count == 1)
            {
                qMin1 = qMin2 = qMin3 = tiers[0];
            }
            else
            {
                qMin1 = minQ > 0 ? minQ : targetQ;
                qMin2 = qMin1;
                qMin3 = targetQ > 0 ? targetQ : qualityMax;
            }
        }
        else if (requiredQuality > 0 || (!r.CanHq && minQ > 0))
        {
            // Hard-threshold recipe (e.g., 7.55 Waterway / 6.3 Water Otter / 7.55 Ascendant Twine)
            // Matches Artisan/GameInterop/Crafting.cs:218-221
            int req = requiredQuality > 0 ? requiredQuality : minQ;
            requiredQuality = req;
            qMin1 = req;
            qMin2 = req;
            qMin3 = req;
            qualityMax = req;
        }
        else if (r.CanHq)
        {
            qMin1 = 0;
            qMin2 = 0;
            qMin3 = qualityMax;
        }
        else if (targetQ > 0)
        {
            qMin1 = 0;
            qMin2 = 0;
            qMin3 = targetQ;
        }

        int condFlags = r.ConditionsFlag;
        if (condFlags == 0)
            condFlags = isExpert ? 1523 : 15;

        var probs = BuildConditionProbabilities(r.ConditionProbs, condFlags, isExpert, c.Level);

        int shCharges = r.StellarSteadyHandCharges;
        int mmCharges = r.MaterialMiracleCharges;

        return new CraftState
        {
            StatCraftsmanship = c.Craftsmanship,
            StatControl = c.Control,
            StatCP = c.MaxCp,
            StatLevel = c.Level,
            UnlockedManipulation = c.Manipulation,
            Specialist = c.Specialist,
            SplendorCosmic = c.SplendorousGoodBonus,

            CraftHQ = r.CanHq,
            CraftCollectible = isCollectable,
            CraftExpert = isExpert,
            IshgardExpert = isIshgard,
            IsCosmic = isCosmic,
            CraftLevel = r.ClassJobLevel > 0 ? r.ClassJobLevel : c.Level,
            CraftDurability = maxDurability,
            CraftProgress = r.MaxProgress,
            CraftProgressDivider = r.ProgressDivider,
            CraftProgressModifier = r.ProgressModifier,
            CraftQualityDivider = r.QualityDivider,
            CraftQualityModifier = r.QualityModifier,
            CraftQualityMax = qualityMax,
            CraftQualityMin1 = qMin1,
            CraftQualityMin2 = qMin2,
            CraftQualityMin3 = qMin3,
            CraftRequiredQuality = requiredQuality,
            ConditionFlags = (ConditionFlags)condFlags,
            CraftConditionProbabilities = probs,
            MissionHasMaterialMiracle = mmCharges > 0,
            MissionHasSteadyHand = shCharges > 0,
            CurrentSteadyHandCharges = shCharges,
            InitialQuality = r.InitialQuality,
            RecipeId = (uint)Math.Max(0, caseDto.RecipeId),
        };
    }

    private static List<int> ParseGradeThresholds(JsonElement? element)
    {
        var list = new List<int>();
        if (element is not { } el)
            return list;

        if (el.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in el.EnumerateArray())
            {
                if (item.ValueKind == JsonValueKind.Number && item.TryGetInt32(out int v) && v > 0)
                    list.Add(v);
            }
        }
        else if (el.ValueKind == JsonValueKind.Object)
        {
            if (el.TryGetProperty("quality_tiers", out var tiersEl) && tiersEl.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in tiersEl.EnumerateArray())
                {
                    if (item.ValueKind == JsonValueKind.Number && item.TryGetInt32(out int v) && v > 0)
                        list.Add(v);
                }
            }
        }
        return list;
    }
}

internal sealed class CaseDto
{
    [JsonPropertyName("id")] public string? Id { get; set; }
    [JsonPropertyName("recipe_id")] public int RecipeId { get; set; }
    [JsonPropertyName("patch")] public string? Patch { get; set; }
    [JsonPropertyName("expansion")] public string? Expansion { get; set; }
    [JsonPropertyName("category")] public string? Category { get; set; }
    [JsonPropertyName("max_steps")] public int MaxSteps { get; set; }
    [JsonPropertyName("recipe")] public RecipeDto? Recipe { get; set; }
    [JsonPropertyName("crafter")] public CrafterDto? Crafter { get; set; }
}

internal sealed class RecipeDto
{
    [JsonPropertyName("job")] public string? Job { get; set; }
    [JsonPropertyName("recipe_level")] public int RecipeLevel { get; set; }
    [JsonPropertyName("class_job_level")] public int ClassJobLevel { get; set; }
    [JsonPropertyName("stars")] public int Stars { get; set; }
    [JsonPropertyName("max_progress")] public int MaxProgress { get; set; }
    [JsonPropertyName("max_quality")] public int MaxQuality { get; set; }
    [JsonPropertyName("target_quality")] public int TargetQuality { get; set; }
    [JsonPropertyName("min_quality")] public int MinQuality { get; set; }
    [JsonPropertyName("required_quality")] public int RequiredQuality { get; set; }
    [JsonPropertyName("grade_thresholds")] public JsonElement? GradeThresholds { get; set; }
    [JsonPropertyName("initial_quality")] public int InitialQuality { get; set; }
    [JsonPropertyName("max_durability")] public int MaxDurability { get; set; }
    [JsonPropertyName("durability")] public int Durability { get; set; }
    [JsonPropertyName("progress_divider")] public int ProgressDivider { get; set; }
    [JsonPropertyName("quality_divider")] public int QualityDivider { get; set; }
    [JsonPropertyName("progress_modifier")] public int ProgressModifier { get; set; }
    [JsonPropertyName("quality_modifier")] public int QualityModifier { get; set; }
    [JsonPropertyName("is_expert")] public bool IsExpert { get; set; }
    [JsonPropertyName("is_collectable")] public bool IsCollectable { get; set; }
    [JsonPropertyName("always_collectable")] public bool AlwaysCollectable { get; set; }
    [JsonPropertyName("is_cosmic")] public bool IsCosmic { get; set; }
    [JsonPropertyName("can_hq")] public bool CanHq { get; set; }
    [JsonPropertyName("conditions_flag")] public int ConditionsFlag { get; set; }
    [JsonPropertyName("condition_model")] public string? ConditionModel { get; set; }
    [JsonPropertyName("condition_probs")] public Dictionary<string, double>? ConditionProbs { get; set; }
    [JsonPropertyName("stellar_steady_hand_charges")] public int StellarSteadyHandCharges { get; set; }
    [JsonPropertyName("material_miracle_charges")] public int MaterialMiracleCharges { get; set; }
}

internal sealed class CrafterDto
{
    [JsonPropertyName("profile_name")] public string? ProfileName { get; set; }
    [JsonPropertyName("level")] public int Level { get; set; }
    [JsonPropertyName("craftsmanship")] public int Craftsmanship { get; set; }
    [JsonPropertyName("control")] public int Control { get; set; }
    [JsonPropertyName("max_cp")] public int MaxCp { get; set; }
    [JsonPropertyName("manipulation")] public bool Manipulation { get; set; }
    [JsonPropertyName("specialist")] public bool Specialist { get; set; }
    [JsonPropertyName("splendorous_good_bonus")] public bool SplendorousGoodBonus { get; set; }
    [JsonPropertyName("base_progress")] public int BaseProgress { get; set; }
    [JsonPropertyName("base_quality")] public int BaseQuality { get; set; }
}
