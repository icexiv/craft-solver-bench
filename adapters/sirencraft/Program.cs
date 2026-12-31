using System.Buffers;
using System.Diagnostics;
using System.Text;
using System.Text.Json;
using SirenCraft.Core;
using SirenCraft.Solver;

namespace SirenCraftAdapter;

/// <summary>
/// Thin NDJSON Protocol v1 adapter for extrant/SirenCraft.
/// Mirrors upstream tools/bench/Program.cs without modifying any upstream solver logic.
/// </summary>
internal static class Program
{
    private const string AdapterVersion = "0.1.1";
    private const int ConditionCount = 11;

    private static readonly JsonWriterOptions WriterOptions = new()
    {
        Indented = false,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
    };

    private static readonly ArrayBufferWriter<byte> OutputBuffer = new(512);
    private static readonly Utf8JsonWriter OutputWriter = new(OutputBuffer, WriterOptions);
    private static readonly string[] ActionNames = BuildActionNames();

    private static string[] BuildActionNames()
    {
        var values = Enum.GetValues<CraftAction>();
        var max = 0;
        foreach (var v in values)
        {
            if ((int)v > max)
                max = (int)v;
        }
        var table = new string[max + 1];
        foreach (var v in values)
        {
            table[(int)v] = v switch
            {
                CraftAction.SteadyHand => "StellarSteadyHand",
                CraftAction.MastersMend => "MasterMend",
                _ => v.ToString(),
            };
        }
        return table;
    }

    private static Utf8JsonWriter BeginJson()
    {
        OutputBuffer.Clear();
        OutputWriter.Reset(OutputBuffer);
        return OutputWriter;
    }

    private static void FlushJson(Stream stdout)
    {
        OutputWriter.Flush();
        OutputBuffer.GetSpan(1)[0] = (byte)'\n';
        OutputBuffer.Advance(1);
        stdout.Write(OutputBuffer.WrittenSpan);
        stdout.Flush();
    }

    private static int Main(string[] args)
    {
        var depth = 2;
        string? weightsPath = null;
        for (var i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--depth" when i + 1 < args.Length:
                    depth = int.Parse(args[++i]);
                    break;
                case "--weights" when i + 1 < args.Length:
                    weightsPath = args[++i];
                    break;
                case "-h":
                case "--help":
                    Console.Error.WriteLine("Usage: SirenCraftAdapter [--depth 2] [--weights path/to/expert.net]");
                    return 0;
                default:
                    Console.Error.WriteLine($"[sirencraft-adapter] Unknown argument: {args[i]}");
                    return 2;
            }
        }

        var dataRoot = Path.Combine(AppContext.BaseDirectory, "data");
        var data = new GameData(dataRoot);
        var netPath = weightsPath ?? Path.Combine(dataRoot, "solver", "expert.net");
        var planner = new Planner(ValueNet.Load(netPath)) { Inner = 2 };

        using var stdout = Console.OpenStandardOutput();
        using var input = new StreamReader(Console.OpenStandardInput(), Encoding.UTF8);

        Advisor? advisor = null;
        try
        {
            while (input.ReadLine() is { } line)
            {
                if (string.IsNullOrWhiteSpace(line))
                    continue;

                using var message = JsonDocument.Parse(line);
                var m = message.RootElement;
                var id = m.TryGetProperty("req_id"u8, out var x) ? x.GetInt64() : 0L;
                try
                {
                    var opEl = m.GetProperty("op"u8);
                    if (opEl.ValueEquals("step"u8))
                    {
                        if (advisor is null)
                        {
                            WriteError(stdout, id, "step_before_episode_start");
                            continue;
                        }
                        var clock = Stopwatch.StartNew();
                        var state = ReadState(m.GetProperty("state"u8));
                        var action = advisor.Decide(state);
                        var wallUs = (long)clock.Elapsed.TotalMicroseconds;
                        if (action == CraftAction.None)
                        {
                            WriteError(stdout, id, "solver_returned_none");
                            continue;
                        }
                        var w = BeginJson();
                        w.WriteStartObject();
                        w.WriteNumber("req_id"u8, id);
                        w.WriteBoolean("ok"u8, true);
                        w.WriteString("action"u8, Name(action));
                        w.WriteNumber("solve_wall_us"u8, wallUs);
                        w.WriteEndObject();
                        FlushJson(stdout);
                    }
                    else if (opEl.ValueEquals("episode_start"u8))
                    {
                        var clock = Stopwatch.StartNew();
                        var (adv, reason) = StartEpisode(data, planner, depth, m.GetProperty("case"u8));
                        advisor = adv;
                        var w = BeginJson();
                        w.WriteStartObject();
                        w.WriteNumber("req_id"u8, id);
                        w.WriteBoolean("ok"u8, true);
                        if (adv is null)
                        {
                            w.WriteBoolean("supported"u8, false);
                            if (reason is not null)
                                w.WriteString("reason"u8, reason);
                            else
                                w.WriteNull("reason"u8);
                        }
                        else
                        {
                            w.WriteBoolean("supported"u8, true);
                        }
                        w.WriteNumber("prepare_wall_ms"u8, clock.Elapsed.TotalMilliseconds);
                        w.WriteEndObject();
                        FlushJson(stdout);
                    }
                    else if (opEl.ValueEquals("episode_end"u8) || opEl.ValueEquals("mission_end"u8))
                    {
                        WriteSimpleOk(stdout, id);
                    }
                    else if (opEl.ValueEquals("hello"u8))
                    {
                        var w = BeginJson();
                        w.WriteStartObject();
                        w.WriteBoolean("ok"u8, true);
                        w.WriteString("solver_id"u8, $"sirencraft-{depth}ply");
                        w.WriteString("solver_name"u8, $"SirenCraft ({depth}-ply Expectimax)");
                        w.WriteString("mode"u8, "step"u8);
                        w.WriteString("device"u8, "cpu"u8);
                        w.WritePropertyName("supported_actions"u8);
                        w.WriteStartArray();
                        foreach (var info in ActionInfo.All)
                            w.WriteStringValue(Name(info.Action));
                        w.WriteEndArray();
                        w.WriteString("version"u8, AdapterVersion);
                        w.WritePropertyName("capabilities"u8);
                        w.WriteStartObject();
                        w.WriteBoolean("mission_context"u8, false);
                        w.WriteBoolean("time_budget_aware"u8, false);
                        w.WriteBoolean("supports_stellar_steady_hand"u8, true);
                        w.WriteString("supports_material_miracle"u8, "full"u8);
                        w.WriteBoolean("macro_reads_good_bonus"u8, true);
                        w.WriteBoolean("timing_sensitive"u8, false);
                        w.WriteString("compute_profile"u8, "heap_managed"u8);
                        w.WriteString("memory_profile"u8, "low"u8);
                        w.WriteBoolean("prefers_isolated_process"u8, false);
                        w.WriteEndObject();
                        w.WriteNull("error"u8);
                        w.WriteEndObject();
                        FlushJson(stdout);
                    }
                    else if (opEl.ValueEquals("mission_start"u8))
                    {
                        var w = BeginJson();
                        w.WriteStartObject();
                        w.WriteNumber("req_id"u8, id);
                        w.WriteBoolean("ok"u8, true);
                        w.WriteBoolean("supported"u8, true);
                        w.WriteEndObject();
                        FlushJson(stdout);
                    }
                    else if (opEl.ValueEquals("shutdown"u8))
                    {
                        var w = BeginJson();
                        w.WriteStartObject();
                        w.WriteBoolean("ok"u8, true);
                        w.WriteEndObject();
                        FlushJson(stdout);
                        return 0;
                    }
                    else
                    {
                        WriteSimpleOk(stdout, id);
                    }
                }
                catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or ArgumentException or FormatException)
                {
                    WriteError(stdout, id, $"{e.GetType().Name}: {e.Message}");
                }
            }
        }
        finally
        {
            OutputWriter.Dispose();
        }

        return 0;
    }

    private static void WriteSimpleOk(Stream stdout, long id)
    {
        var w = BeginJson();
        w.WriteStartObject();
        w.WriteNumber("req_id"u8, id);
        w.WriteBoolean("ok"u8, true);
        w.WriteEndObject();
        FlushJson(stdout);
    }

    private static void WriteError(Stream stdout, long id, string error)
    {
        var w = BeginJson();
        w.WriteStartObject();
        w.WriteNumber("req_id"u8, id);
        w.WriteBoolean("ok"u8, false);
        w.WriteString("error"u8, error);
        w.WriteEndObject();
        FlushJson(stdout);
    }

    private static (Advisor? Advisor, string? UnsupportedReason) StartEpisode(
        GameData data,
        Planner planner,
        int depth,
        JsonElement c)
    {
        var r = c.GetProperty("recipe"u8);
        var p = c.GetProperty("crafter"u8);
        var recipeId = c.GetProperty("recipe_id"u8).GetInt32();
        if (!data.Recipes.TryGetValue(recipeId, out var recipe))
            return (null, $"recipe_id_not_in_gamedata:{recipeId}");

        var target = r.GetProperty("target_quality"u8).GetInt32();
        // Match upstream tools/bench/Program.cs: required-quality recipes target required quality directly;
        // others use Advisor's multi-tier ladder when top-tier confidence is below threshold.
        if (recipe.RequiredQuality > 0)
            recipe = recipe with { RequiredQuality = target };

        var crafter = new Crafter
        {
            Gear = new Stats(
                GetInt(p, "craftsmanship"u8),
                GetInt(p, "control"u8),
                GetInt(p, "max_cp"u8)),
            Level = GetInt(p, "level"u8),
            Specialist = p.GetProperty("specialist"u8).GetBoolean(),
            ManipulationUnlocked = p.GetProperty("manipulation"u8).GetBoolean(),
            EnhancedGood = p.GetProperty("splendorous_good_bonus"u8).GetBoolean(),
        };

        var odds = new double[ConditionCount];
        foreach (var o in r.GetProperty("condition_probs"u8).EnumerateObject())
            odds[(int)ParseConditionName(o.Name)] = o.Value.GetDouble();
        var total = 0.0;
        for (var i = 0; i < odds.Length; i++)
            total += odds[i];
        if (total <= 0)
        {
            odds[(int)Condition.Normal] = 1.0;
            total = 1.0;
        }
        for (var i = 0; i < odds.Length; i++)
            odds[i] /= total;

        int? miracles = r.TryGetProperty("material_miracle_charges"u8, out var mmEl) ? mmEl.GetInt32() : null;
        int? steadyHands = r.TryGetProperty("stellar_steady_hand_charges"u8, out var shEl) ? shEl.GetInt32() : null;

        var spec = CraftFactory.Create(data, recipe, crafter).With(
            odds: odds,
            miracles: miracles,
            steadyHands: steadyHands);

        var maxProg = r.GetProperty("max_progress"u8).GetInt32();
        var maxQual = r.GetProperty("max_quality"u8).GetInt32();
        var maxDur = r.GetProperty("max_durability"u8).GetInt32();
        var baseProg = GetInt(p, "base_progress"u8);
        var baseQual = GetInt(p, "base_quality"u8);
        if (spec.MaxProgress != maxProg || spec.MaxQuality != maxQual || spec.MaxDurability != maxDur ||
            spec.BaseProgress != baseProg || spec.BaseQuality != baseQual)
        {
            Console.Error.WriteLine(
                $"[sirencraft-adapter] spec diff recipe={recipe.Id}: " +
                $"prog {spec.MaxProgress}/{maxProg}, qual {spec.MaxQuality}/{maxQual}, " +
                $"dur {spec.MaxDurability}/{maxDur}, bp {spec.BaseProgress}/{baseProg}, bq {spec.BaseQuality}/{baseQual}");
        }

        return (new Advisor(planner, recipe, spec, target, depth), null);
    }

    private static string Name(CraftAction a)
    {
        var idx = (int)a;
        if ((uint)idx < (uint)ActionNames.Length)
            return ActionNames[idx];
        return a.ToString();
    }

    private static int GetInt(JsonElement obj, ReadOnlySpan<byte> prop) =>
        obj.GetProperty(prop).GetInt32();

    private static byte GetByte(JsonElement obj, ReadOnlySpan<byte> prop) =>
        obj.GetProperty(prop).GetByte();

    private static bool GetBool(JsonElement obj, ReadOnlySpan<byte> prop) =>
        obj.GetProperty(prop).GetBoolean();

    private static Condition ParseConditionName(string name) => name switch
    {
        "Normal" => Condition.Normal,
        "Good" => Condition.Good,
        "Excellent" => Condition.Excellent,
        "Poor" => Condition.Poor,
        "Centered" => Condition.Centered,
        "Sturdy" => Condition.Sturdy,
        "Pliant" => Condition.Pliant,
        "Malleable" => Condition.Malleable,
        "Primed" => Condition.Primed,
        "GoodOmen" => Condition.GoodOmen,
        "Robust" => Condition.Robust,
        _ => Enum.Parse<Condition>(name),
    };

    private static Condition ParseCondition(JsonElement el)
    {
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
        return Enum.Parse<Condition>(el.GetString()!);
    }

    private static Combo ParseCombo(JsonElement el)
    {
        if (el.ValueKind != JsonValueKind.String || el.ValueEquals("None"u8)) return Combo.None;
        if (el.ValueEquals("BasicTouch"u8)) return Combo.BasicTouch;
        if (el.ValueEquals("StandardTouch"u8)) return Combo.StandardTouch;
        if (el.ValueEquals("Observe"u8)) return Combo.Observe;
        return Combo.None;
    }

    private static CraftState ReadState(JsonElement s)
    {
        var b = s.GetProperty("buffs"u8);
        return new CraftState
        {
            Progress = s.GetProperty("progress"u8).GetInt32(),
            Quality = s.GetProperty("quality"u8).GetInt32(),
            Durability = s.GetProperty("durability"u8).GetInt16(),
            CP = s.GetProperty("cp"u8).GetInt16(),
            Step = s.GetProperty("step"u8).GetInt16(),
            Condition = ParseCondition(s.GetProperty("condition"u8)),
            Combo = ParseCombo(b.GetProperty("combo"u8)),
            InnerQuiet = GetByte(b, "inner_quiet"u8),
            WasteNot = GetByte(b, "waste_not"u8),
            Manipulation = GetByte(b, "manipulation"u8),
            GreatStrides = GetByte(b, "great_strides"u8),
            Innovation = GetByte(b, "innovation"u8),
            Veneration = GetByte(b, "veneration"u8),
            MuscleMemory = GetByte(b, "muscle_memory"u8),
            FinalAppraisal = GetByte(b, "final_appraisal"u8),
            Expedience = GetBool(b, "expedience"u8) ? (byte)1 : (byte)0,
            TrainedPerfectionReady = GetBool(b, "trained_perfection_available"u8),
            TrainedPerfectionActive = GetBool(b, "trained_perfection_active"u8),
            HeartAndSoulReady = GetBool(b, "heart_and_soul_available"u8),
            HeartAndSoulActive = GetBool(b, "heart_and_soul_active"u8),
            QuickInnovationLeft = GetBool(b, "quick_innovation_available"u8) ? (byte)1 : (byte)0,
            CarefulObservationLeft = GetByte(b, "careful_observation_charges"u8),
            SteadyHand = GetByte(s, "steady_hand_left"u8),
            SteadyHandLeft = GetByte(s, "steady_hand_charges"u8),
            MaterialMiracleMs = GetInt(s, "material_miracle_left"u8) * 1000,
            MaterialMiracleLeft = GetByte(s, "material_miracle_charges"u8),
        };
    }
}
