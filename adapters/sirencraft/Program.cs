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

        using var output = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true };
        using var input = new StreamReader(Console.OpenStandardInput(), Encoding.UTF8);

        Advisor? advisor = null;
        while (input.ReadLine() is { } line)
        {
            if (string.IsNullOrWhiteSpace(line))
                continue;

            using var message = JsonDocument.Parse(line);
            var m = message.RootElement;
            var id = m.TryGetProperty("req_id", out var x) ? x.GetInt64() : 0L;
            object reply;
            try
            {
                switch (m.GetProperty("op").GetString())
                {
                    case "hello":
                        reply = new
                        {
                            ok = true,
                            solver_id = $"sirencraft-{depth}ply",
                            solver_name = $"SirenCraft ({depth}-ply Expectimax)",
                            mode = "step",
                            device = "cpu",
                            supported_actions = ActionInfo.All.ToArray().Select(a => Name(a.Action)),
                            version = AdapterVersion,
                            error = (string?)null,
                        };
                        break;

                    case "episode_start":
                        {
                            var clock = Stopwatch.StartNew();
                            var (adv, reason) = StartEpisode(data, planner, depth, m.GetProperty("case"));
                            advisor = adv;
                            if (adv is null)
                            {
                                reply = new
                                {
                                    req_id = id,
                                    ok = true,
                                    supported = false,
                                    reason,
                                    prepare_wall_ms = clock.Elapsed.TotalMilliseconds,
                                };
                            }
                            else
                            {
                                reply = new
                                {
                                    req_id = id,
                                    ok = true,
                                    supported = true,
                                    prepare_wall_ms = clock.Elapsed.TotalMilliseconds,
                                };
                            }
                            break;
                        }

                    case "step":
                        {
                            if (advisor is null)
                            {
                                reply = new { req_id = id, ok = false, error = "step_before_episode_start" };
                                break;
                            }
                            var clock = Stopwatch.StartNew();
                            var state = ReadState(m.GetProperty("state"));
                            var action = advisor.Decide(state);
                            var wallUs = (long)clock.Elapsed.TotalMicroseconds;
                            if (action == CraftAction.None)
                            {
                                reply = new { req_id = id, ok = false, error = "solver_returned_none" };
                                break;
                            }
                            reply = new
                            {
                                req_id = id,
                                ok = true,
                                action = Name(action),
                                solve_wall_us = wallUs,
                            };
                            break;
                        }

                    case "mission_start":
                        reply = new { req_id = id, ok = true, supported = true };
                        break;

                    case "episode_end":
                    case "mission_end":
                        reply = new { req_id = id, ok = true };
                        break;

                    case "shutdown":
                        output.WriteLine("{\"ok\":true}");
                        return 0;

                    default:
                        reply = new { req_id = id, ok = true };
                        break;
                }
            }
            catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or ArgumentException or FormatException)
            {
                reply = new { req_id = id, ok = false, error = $"{e.GetType().Name}: {e.Message}" };
            }

            output.WriteLine(JsonSerializer.Serialize(reply));
        }

        return 0;
    }

    private static (Advisor? Advisor, string? UnsupportedReason) StartEpisode(
        GameData data,
        Planner planner,
        int depth,
        JsonElement c)
    {
        var r = c.GetProperty("recipe");
        var p = c.GetProperty("crafter");
        var recipeId = c.GetProperty("recipe_id").GetInt32();
        if (!data.Recipes.TryGetValue(recipeId, out var recipe))
            return (null, $"recipe_id_not_in_gamedata:{recipeId}");

        int P(string n) => p.GetProperty(n).GetInt32();
        var target = r.GetProperty("target_quality").GetInt32();
        // Match upstream tools/bench/Program.cs: required-quality recipes target required quality directly;
        // others use Advisor's multi-tier ladder when top-tier confidence is below threshold.
        if (recipe.RequiredQuality > 0)
            recipe = recipe with { RequiredQuality = target };

        var crafter = new Crafter
        {
            Gear = new Stats(P("craftsmanship"), P("control"), P("max_cp")),
            Level = P("level"),
            Specialist = p.GetProperty("specialist").GetBoolean(),
            ManipulationUnlocked = p.GetProperty("manipulation").GetBoolean(),
            EnhancedGood = p.GetProperty("splendorous_good_bonus").GetBoolean(),
        };

        var odds = new double[Enum.GetValues<Condition>().Length];
        foreach (var o in r.GetProperty("condition_probs").EnumerateObject())
            odds[(int)Enum.Parse<Condition>(o.Name)] = o.Value.GetDouble();
        var total = odds.Sum();
        if (total <= 0)
        {
            odds[(int)Condition.Normal] = 1.0;
            total = 1.0;
        }
        var normOdds = odds.Select(o => o / total).ToArray();

        int? miracles = r.TryGetProperty("material_miracle_charges", out var mmEl) ? mmEl.GetInt32() : null;
        int? steadyHands = r.TryGetProperty("stellar_steady_hand_charges", out var shEl) ? shEl.GetInt32() : null;

        var spec = CraftFactory.Create(data, recipe, crafter).With(
            odds: normOdds,
            miracles: miracles,
            steadyHands: steadyHands);

        var maxProg = r.GetProperty("max_progress").GetInt32();
        var maxQual = r.GetProperty("max_quality").GetInt32();
        var maxDur = r.GetProperty("max_durability").GetInt32();
        var baseProg = P("base_progress");
        var baseQual = P("base_quality");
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

    private static string Name(CraftAction a) => a switch
    {
        CraftAction.SteadyHand => "StellarSteadyHand",
        CraftAction.MastersMend => "MasterMend",
        _ => a.ToString(),
    };

    private static CraftState ReadState(JsonElement s)
    {
        var b = s.GetProperty("buffs");
        byte N(string n) => b.GetProperty(n).GetByte();
        bool Is(string n) => b.GetProperty(n).GetBoolean();
        return new CraftState
        {
            Progress = s.GetProperty("progress").GetInt32(),
            Quality = s.GetProperty("quality").GetInt32(),
            Durability = s.GetProperty("durability").GetInt16(),
            CP = s.GetProperty("cp").GetInt16(),
            Step = s.GetProperty("step").GetInt16(),
            Condition = Enum.Parse<Condition>(s.GetProperty("condition").GetString()!),
            Combo = b.GetProperty("combo").GetString() switch
            {
                "BasicTouch" => Combo.BasicTouch,
                "StandardTouch" => Combo.StandardTouch,
                "Observe" => Combo.Observe,
                _ => Combo.None,
            },
            InnerQuiet = N("inner_quiet"),
            WasteNot = N("waste_not"),
            Manipulation = N("manipulation"),
            GreatStrides = N("great_strides"),
            Innovation = N("innovation"),
            Veneration = N("veneration"),
            MuscleMemory = N("muscle_memory"),
            FinalAppraisal = N("final_appraisal"),
            Expedience = Is("expedience") ? (byte)1 : (byte)0,
            TrainedPerfectionReady = Is("trained_perfection_available"),
            TrainedPerfectionActive = Is("trained_perfection_active"),
            HeartAndSoulReady = Is("heart_and_soul_available"),
            HeartAndSoulActive = Is("heart_and_soul_active"),
            QuickInnovationLeft = Is("quick_innovation_available") ? (byte)1 : (byte)0,
            CarefulObservationLeft = N("careful_observation_charges"),
            SteadyHand = s.GetProperty("steady_hand_left").GetByte(),
            SteadyHandLeft = s.GetProperty("steady_hand_charges").GetByte(),
            MaterialMiracleMs = s.GetProperty("material_miracle_left").GetInt32() * 1000,
            MaterialMiracleLeft = s.GetProperty("material_miracle_charges").GetByte(),
        };
    }
}
