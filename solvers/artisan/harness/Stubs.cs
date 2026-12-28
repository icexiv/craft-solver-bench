// Minimal headless host stubs allowing verbatim upstream Artisan/CraftingLogic/*.cs
// to compile and run on Linux .NET 10 without Dalamud, ECommons, ImGui, or Lumina.

using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Numerics;
using System.Reflection;
using Artisan.CraftingLogic;
using Artisan.CraftingLogic.CraftData;
using Artisan.CraftingLogic.Solvers;
using Artisan.RawInformation.Character;

namespace Lumina.Excel.Sheets
{
    public struct RowRef<T> where T : struct
    {
        public uint RowId;
        public T Value;
    }

    public struct RecipeLevelTable
    {
        public uint RowId;
        public byte ClassJobLevel;
        public int Difficulty;
        public uint Quality;
        public ushort Durability;
        public byte ProgressDivider;
        public byte ProgressModifier;
        public byte QualityDivider;
        public byte QualityModifier;
        public ushort ConditionsFlag;
    }

    public struct Recipe
    {
        public uint RowId;
        public int Number;
        public ushort DifficultyFactor;
        public ushort QualityFactor;
        public ushort DurabilityFactor;
        public byte MaterialQualityFactor;
        public RowRef<RecipeLevelTable> RecipeLevelTable;
    }

    public struct Item
    {
        public uint RowId;
        public bool CanBeHq;
        public RowRef<ItemLevel> LevelItem;
    }

    public struct ItemLevel
    {
        public uint RowId;
    }

    public struct ClassJobRef
    {
        public uint RowId;
    }

    public struct Action
    {
        public uint RowId;
        public string Name;
        public byte ClassJobLevel;
        public byte PrimaryCostValue;
        public ClassJobRef ClassJob;
    }

    public struct CraftAction
    {
        public uint RowId;
        public string Name;
        public byte ClassJobLevel;
        public byte Cost;
        public ClassJobRef ClassJobCategory;
    }
}

namespace ECommons.ExcelServices
{
    public enum Job : uint
    {
        CRP = 8,
        BSM = 9,
        ARM = 10,
        GSM = 11,
        LTW = 12,
        WVR = 13,
        ALC = 14,
        CUL = 15,
    }
}

namespace ECommons.DalamudServices
{
    public static class Svc
    {
        public static readonly StubLog Log = new();
    }

    public sealed class StubLog
    {
        public void Error(Exception? ex, string message) { }
        public void Error(string message) { }
        public void Debug(string message) { }
        public void Warning(string message) { }
        public void Information(string message) { }
    }
}

namespace Dalamud.Interface.Colors
{
    public static class ImGuiColors
    {
        public static readonly Vector4 DalamudRed = new(1f, 0f, 0f, 1f);
        public static readonly Vector4 ParsedGreen = new(0f, 1f, 0f, 1f);
    }
}

namespace Artisan.UI
{
    public static class Theme
    {
        public static Vector4 Text => Vector4.One;
        public static Vector4 Readable(Vector4 c) => c;
    }
}

namespace Artisan.GameInterop
{
    public static class Crafting
    {
        public static int HeadlessDelineationCount = 999;
        public static int DelineationCount() => HeadlessDelineationCount;
    }
}

namespace Artisan.GameInterop.CSExt
{
    public unsafe struct RecipeNoteEntry
    {
        public int[] GetAssignedHQIngredients() => Array.Empty<int>();
    }

    public unsafe struct RecipeNoteRecipeData
    {
        public static RecipeNoteRecipeData* Ptr() => null;
        public RecipeNoteEntry* FindRecipeById(uint recipeId) => null;
    }
}

namespace Artisan.RawInformation
{
    using ECommons.ExcelServices;
    using Lumina.Excel.Sheets;

    public readonly record struct StubIngredient(RowRef<Item> Item, int Amount);

    public static class HelperExtensions
    {
        public static IEnumerable<StubIngredient> Ingredients(this Recipe _) => Array.Empty<StubIngredient>();
    }

    public static class AddonExtensions
    {
        public static string ProgressString => "Progress";
        public static string QualityString => "Quality";
        public static string ConditionString => "Condition";
        public static string DurabilityString => "Durability";
        public static string ToLocalizedString(this Condition condition) => condition.ToString();
    }

    public sealed class StubSheet<T> : List<T> where T : struct
    {
        public T? GetRow(uint rowId) => null;
    }

    public static class LuminaSheets
    {
        public static readonly Dictionary<uint, CraftAction> CraftActions = new();
        public static readonly Dictionary<uint, Lumina.Excel.Sheets.Action> ActionSheet = new();

        public static StubSheet<T> Sheet<T>() where T : struct => new();

        static LuminaSheets()
        {
            // Exact FFXIV 7.x (Dawntrail) crafting action unlock levels & base CP costs.
            // SkillActionMap's static constructor registers CRP..CUL (8 jobs) by matching Name + ClassJob/ClassJobCategory.
            var entries = new (Skills Skill, byte Level, byte BaseCp)[]
            {
                (Skills.BasicSynthesis,     1,   0),
                (Skills.BasicTouch,         5,  18),
                (Skills.MastersMend,        7,  88),
                (Skills.HastyTouch,         9,   0),
                (Skills.RapidSynthesis,     9,   0),
                (Skills.Observe,           13,   7),
                (Skills.TricksOfTrade,     13,   0),
                (Skills.WasteNot,          15,  56),
                (Skills.Veneration,        15,  18),
                (Skills.StandardTouch,     18,  32),
                (Skills.GreatStrides,      21,  32),
                (Skills.Innovation,        26,  18),
                (Skills.FinalAppraisal,    42,   1),
                (Skills.WasteNot2,         47,  98),
                (Skills.ByregotsBlessing,  50,  24),
                (Skills.PreciseTouch,      53,  18),
                (Skills.MuscleMemory,      54,   6),
                (Skills.CarefulObservation,55,   0),
                (Skills.CarefulSynthesis,  62,   7),
                (Skills.Manipulation,      65,  96),
                (Skills.PrudentTouch,      66,  25),
                (Skills.AdvancedTouch,     68,  46),
                (Skills.Reflect,           69,   6),
                (Skills.PreparatoryTouch,  71,  40),
                (Skills.Groundwork,        72,  18),
                (Skills.DelicateSynthesis, 76,  32),
                (Skills.IntensiveSynthesis,78,   6),
                (Skills.TrainedEye,        80, 250),
                (Skills.HeartAndSoul,      86,   0),
                (Skills.PrudentSynthesis,  88,  18),
                (Skills.TrainedFinesse,    90,  32),
                (Skills.RefinedTouch,      92,  24),
                (Skills.DaringTouch,       96,   0),
                (Skills.QuickInnovation,   96,   0),
                (Skills.ImmaculateMend,    98, 112),
                (Skills.TrainedPerfection,100,   0),
                // Cosmic Exploration duty actions (gated by MaterialMiracleCharges / SteadyHandCharges)
                (Skills.MaterialMiracle,    1,   0),
                (Skills.SteadyHand,         1,   0),
            };

            uint syntheticCraftId = 200000;
            uint syntheticActionId = 60000;

            foreach (var (skill, level, cp) in entries)
            {
                uint baseId = (uint)skill;
                string name = skill.ToString();
                if (baseId >= 100000)
                {
                    // CRP row uses exact enum RowId; other 7 jobs get unique synthetic IDs
                    CraftActions[baseId] = new CraftAction
                    {
                        RowId = baseId,
                        Name = name,
                        ClassJobLevel = level,
                        Cost = cp,
                        ClassJobCategory = new ClassJobRef { RowId = (uint)Job.CRP + 1 },
                    };
                    for (Job j = Job.BSM; j <= Job.CUL; j++)
                    {
                        uint id = syntheticCraftId++;
                        CraftActions[id] = new CraftAction
                        {
                            RowId = id,
                            Name = name,
                            ClassJobLevel = level,
                            Cost = cp,
                            ClassJobCategory = new ClassJobRef { RowId = (uint)j + 1 },
                        };
                    }
                }
                else
                {
                    ActionSheet[baseId] = new Lumina.Excel.Sheets.Action
                    {
                        RowId = baseId,
                        Name = name,
                        ClassJobLevel = level,
                        PrimaryCostValue = cp,
                        ClassJob = new ClassJobRef { RowId = (uint)Job.CRP },
                    };
                    for (Job j = Job.BSM; j <= Job.CUL; j++)
                    {
                        uint id = syntheticActionId++;
                        ActionSheet[id] = new Lumina.Excel.Sheets.Action
                        {
                            RowId = id,
                            Name = name,
                            ClassJobLevel = level,
                            PrimaryCostValue = cp,
                            ClassJob = new ClassJobRef { RowId = (uint)j },
                        };
                    }
                }
            }
        }
    }

    public static class SheetExtensions
    {
        public static string NameOfAction(this Skills skill, bool raphParseEn = false) => skill.ToString();

        public static string NameOfBuff(this ushort id) => $"Buff#{id}";

        public static int StandardCPCost(this Skills skill)
        {
            var id = skill.ActionId(Job.CRP);
            return id == 0 ? 0 : id < 100000 ? LuminaSheets.ActionSheet[id].PrimaryCostValue : LuminaSheets.CraftActions[id].Cost;
        }
    }
}

namespace Artisan.CraftingLogic
{
    public static class EnumAttributeExtensions
    {
        public static T GetAttribute<T>(this Enum value) where T : Attribute
        {
            var member = value.GetType().GetMember(value.ToString()).FirstOrDefault();
            return member?.GetCustomAttribute<T>() ?? (T)Activator.CreateInstance(typeof(T), value.ToString())!;
        }
    }

    public class RecipeConfig
    {
        public uint ExpertMaxSteadyUses;
        public uint ExpertMaxMaterialMiracleUses;
        public uint ExpertMinimumStepsBeforeMiracle;
        public ExpertSolverSettings.MMSet expertUseMMWhen = ExpertSolverSettings.MMSet.Steps;
    }

    public static class CraftingProcessor
    {
        public static ISolverDefinition.Desc GetSolverForRecipe(RecipeConfig? config, CraftState craft) => default;
    }
}

namespace Artisan
{
    public enum StandardOpener
    {
        MuscleMemory,
        Reflect,
        Dynamic,
    }

    public sealed class Configuration
    {
        public int MaxPercentage = 100;
        public int SolverCollectibleMode = 3;
        public StandardOpener StandardOpener = StandardOpener.MuscleMemory;
        public bool UseTricksGood = false;
        public bool UseTricksExcellent = false;
        public bool UseSpecialist = false;
        public int MaxIQPrepTouch = 10;
        public int StandardMMUses = 0;
        public int StandardMMSteps = 10;
        public bool StandardSolverLookahead = true;
        public bool ExpertSolverLookahead = true;
        public bool ReplicateMacroDelay = false;
        public int AutoDelay = 0;
        public bool DelayRecommendation = false;
        public int RecommendationDelay = 0;
        public ExpertSolverSettings ExpertSolverConfig = new();
    }

    internal static class P
    {
        public static Configuration Config = new();
    }

    internal static class SolversStrings
    {
        public static string StandardRecipeSolver => "Standard Recipe Solver";
        public static string ExpertRecipeSolver => "Expert Recipe Solver";
        public static string ProgressOnlySolver => "Progress Only Solver";
        public static string ExpertPlannedComment => "Expert plan ({0}/{1})";
        public static string ExpertPlanHelp => "Lookahead ({0} samples)";
        public static string ExpertPlanRulesSaid => "Rules said {0}";
        public static string ExpertPlanFootnote => "{0} ({1})";
        public static string OpenerComment => "Opener";
        public static string ExpertOpenerCommentHelp => "Opener {0} ({1}, {2})";
        public static string DynamicOpenerComment => "Dynamic opener";
        public static string DynamicOpenerCommentHelp => "Dynamic {0} vs {1} ({2}, {3}, {4})";
        public static string LookaheadComment => "Lookahead (rules: {0})";
        public static string LookaheadCommentHelp => "Lookahead (rules: {0}; {1}, {2})";
        public static string OpenerCommentHelp => "Opener {0} ({1}, {2})";
        public static string PlannedComment => "Planned ({0}/{1})";
        public static string PlannedCommentHelp => "Planned {0}/{1} ({2}, {3})";
    }

    internal static class SettingsStrings
    {
        public static string ExpertSolverLookahead => "Expert Solver Lookahead";
        public static string StandardSolverLookahead => "Standard Solver Lookahead";
        public static string StandardDynamicOpener => "Dynamic Opener";
        public static string StandardOpener => "Standard Opener";
    }

    internal static class ExpertSolverStrings
    {
        public static string SetTPEarlyX => "{0}";
        public static string SetTPEarlyXBuildX => "{0} {1}";
        public static string SetTPEarlyEitherActionBasedOnX => "{0}";
        public static string SetTPLateOptimalXActionAtMaxX => "{0} {1}";
        public static string SetAfterXSteps => "Steps";
        public static string SetAfterTheSpecialOpenerAction => "Opener";
        public static string SetAtTheStartOfTheXPhase => "{0}";
        public static string SetAlwaysUseX => "{0}";
        public static string SetOnlyIfTheRecipeDoesNotHaveX => "{0}";
        public static string SetAlways => "Always";
        public static string SetNever => "Never";
        public static string SetNeverForceProgress => "Never";
        public static string SetForceProgressUponReaching10XStacks => "{0}";
        public static string SetForceProgressASAPAfterOpener => "ASAP";
        public static string SetUseXForABetterXAsLongAsXIsntOn => "{0} {1} {2}";
        public static string SetUseXForABetterXEvenDuringX => "{0} {1} {2}";
        public static string SetDontUseXJustKeepGoing => "{0}";
        public static string SetDontUseX => "{0}";
        public static string SetUseXAsLongAsXIsOn => "{0} {1}";
        public static string SetUseXRegardlessOfBuffs => "{0}";
        public static string SetUseXOnAnyQualityAction => "{0}";
        public static string SetOnlyUseXOnFreeX => "{0} {1}";
        public static string SetDontUseXSaveForFinisher => "{0}";
    }

    internal static class SimulatorStrings
    {
        public static string ResultShouldNotSee => "Error";
        public static string ResultNoValidSolver => "No valid solver";
        public static string ResultSimulating => "Simulating...";
        public static string ResultDidNotFinish => "Did not finish";
        public static string ResultFailedDurability => "Failed durability ({0}%/{1}%)";
        public static string ResultFailedMinQuality => "Failed min quality ({0}%/{1}%)";
        public static string ResultThreshold1 => "Q1 ({0}s)";
        public static string ResultThreshold2 => "Q2 ({0}s)";
        public static string ResultThreshold3 => "Q3 ({0}s)";
        public static string ResultFullQuality => "Max quality ({0}s)";
        public static string ResultSomeQuality => "HQ {0}% ({1}s)";
        public static string ResultNoQualityRequired => "No quality req ({0}s)";
        public static string ResultMetQualityRequired => "Met quality req ({0}s)";
    }
}
