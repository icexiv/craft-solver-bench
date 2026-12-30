using System;
using System.Collections;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading.Tasks;
using Artisan;
using Artisan.CraftingLogic;
using Artisan.CraftingLogic.CraftData;
using Artisan.CraftingLogic.Solvers;
using Artisan.RawInformation.Character;

namespace ArtisanAdapter;

internal enum SolverMode
{
    Standard,
    Expert,
}

internal sealed class EpisodeContext
{
    public required string EpisodeId { get; init; }
    public required string RecipeKey { get; init; }
    public required CraftState Craft { get; init; }
    public required Solver Solver { get; init; }
    public int InitialMaterialMiracleCharges { get; init; }
    public int InitialSteadyHandCharges { get; init; }

    // Cross-step internal state preserved faithfully across protocol steps
    public bool ExpertEmergency;
    public bool ExpertMiracleTrigger;
    public Condition PrevCondition = Condition.Normal;
    public bool PrevMaterialMiracleActive;
    public int ObserveCounter;
    public int MaterialMiraclesUsed;
    public int SteadyHandsUsed;
    public int LastProgress;
    public int LastQuality;
    public bool HasPrevStep;
}

internal static class StaticCacheCleaner
{
    private static readonly FieldInfo? ModelsField = typeof(StandardSolverPlanner).GetField("Models", BindingFlags.Static | BindingFlags.NonPublic);
    private static readonly FieldInfo? PlansField = typeof(StandardSolverPlanner).GetField("Plans", BindingFlags.Static | BindingFlags.NonPublic);
    private static readonly FieldInfo? ScratchesField = typeof(StandardSolverPlanner).GetField("Scratches", BindingFlags.Static | BindingFlags.NonPublic);
    private static readonly FieldInfo? OpenersField = typeof(StandardSolverLookahead).GetField("Openers", BindingFlags.Static | BindingFlags.NonPublic);

    public static void VerifyHooks()
    {
        if (ModelsField == null || PlansField == null || ScratchesField == null || OpenersField == null)
        {
            Console.Error.WriteLine("[artisan-adapter] WARNING: one or more static cache fields were not found via reflection.");
        }
    }

    public static void ClearAll()
    {
        ClearCollection(ModelsField?.GetValue(null));
        ClearCollection(PlansField?.GetValue(null));
        ClearCollection(OpenersField?.GetValue(null));

        if (ScratchesField?.GetValue(null) is { } bag)
        {
            var clearMethod = bag.GetType().GetMethod("Clear", BindingFlags.Public | BindingFlags.Instance);
            if (clearMethod != null)
            {
                clearMethod.Invoke(bag, null);
            }
            else
            {
                var tryTake = bag.GetType().GetMethod("TryTake", BindingFlags.Public | BindingFlags.Instance);
                if (tryTake != null)
                {
                    var args = new object?[] { null };
                    while ((bool)tryTake.Invoke(bag, args)!) { }
                }
            }
        }
    }

    private static void ClearCollection(object? obj)
    {
        if (obj == null)
            return;
        if (obj is IDictionary dict)
        {
            dict.Clear();
            return;
        }
        var clear = obj.GetType().GetMethod("Clear", BindingFlags.Public | BindingFlags.Instance);
        clear?.Invoke(obj, null);
    }
}

internal static class Program
{
    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        PropertyNameCaseInsensitive = true,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
    };

    private static SolverMode _mode = SolverMode.Standard;
    private static bool _clearCacheOnRecipe = true;
    private static bool _clearCacheSpecifiedOnCli;
    private static bool _solverArgSpecifiedOnCli;
    private static bool _threadsSpecifiedOnCli;
    private static int? _configuredThreads;
    private static bool? _useSpecialistOverride;
    private static string? _lastRecipeKey;
    private static readonly List<SolverThreads> CustomSchedulers = new();
    private static readonly Dictionary<string, EpisodeContext> Episodes = new(StringComparer.Ordinal);
    private static readonly ExpertSolverDefinition ExpertDef = new();

    public static int Main(string[] args)
    {
        CultureInfo.DefaultThreadCurrentCulture = CultureInfo.InvariantCulture;
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);

        StandardSolverLookahead.ActionName = static a => a.ToString();
        StaticCacheCleaner.VerifyHooks();

        if (!ParseCliArgs(args))
            return 2;

        ApplyDefaultSolverConfig();

        try
        {
            string? line;
            while ((line = Console.ReadLine()) != null)
            {
                if (string.IsNullOrWhiteSpace(line))
                    continue;

                bool keepRunning = HandleLine(line);
                if (!keepRunning)
                    break;
            }
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"[artisan-adapter] Fatal error: {ex}");
            return 1;
        }
        finally
        {
            StopCustomSchedulers();
            SolverThreads.Stop();
        }

        return 0;
    }

    private static bool ParseCliArgs(string[] args)
    {
        for (int i = 0; i < args.Length; i++)
        {
            string arg = args[i];
            switch (arg)
            {
                case "--solver":
                    if (i + 1 >= args.Length)
                    {
                        Console.Error.WriteLine("[artisan-adapter] Missing value for --solver (expected 'expert' or 'standard').");
                        return false;
                    }
                    if (!TryParseSolverMode(args[++i], out _mode))
                    {
                        Console.Error.WriteLine($"[artisan-adapter] Unknown --solver '{args[i]}' (expected 'expert' or 'standard').");
                        return false;
                    }
                    _solverArgSpecifiedOnCli = true;
                    break;

                case "--clear-cache-on-recipe":
                    _clearCacheOnRecipe = true;
                    _clearCacheSpecifiedOnCli = true;
                    break;

                case "--no-clear-cache-on-recipe":
                    _clearCacheOnRecipe = false;
                    _clearCacheSpecifiedOnCli = true;
                    break;

                case "--threads":
                    if (i + 1 >= args.Length || !int.TryParse(args[++i], out int cliThreads) || cliThreads <= 0)
                    {
                        Console.Error.WriteLine("[artisan-adapter] Invalid value for --threads (expected positive integer).");
                        return false;
                    }
                    _threadsSpecifiedOnCli = true;
                    ConfigureSolverThreads(cliThreads);
                    break;

                case "--no-lookahead":
                    P.Config.StandardSolverLookahead = false;
                    P.Config.ExpertSolverLookahead = false;
                    break;

                case "--samples":
                    if (i + 1 < args.Length && int.TryParse(args[++i], out int samples) && samples > 0)
                        ExpertSolverLookahead.Samples = samples;
                    break;

                case "--beam-width":
                    if (i + 1 < args.Length && int.TryParse(args[++i], out int beam) && beam > 0)
                        StandardSolverPlanner.BeamWidth = beam;
                    break;

                case "--replan-width":
                    if (i + 1 < args.Length && int.TryParse(args[++i], out int replan) && replan > 0)
                        StandardSolverPlanner.ReplanWidth = replan;
                    break;

                case "--opener":
                    if (i + 1 < args.Length && Enum.TryParse<StandardOpener>(args[++i], ignoreCase: true, out var opener))
                        P.Config.StandardOpener = opener;
                    break;

                case "-h":
                case "--help":
                    Console.Error.WriteLine("Usage: ArtisanAdapter --solver <expert|standard> [--threads <N>] [--clear-cache-on-recipe|--no-clear-cache-on-recipe]");
                    return false;

                default:
                    Console.Error.WriteLine($"[artisan-adapter] Unknown argument: {arg}");
                    return false;
            }
        }
        return true;
    }

    private static bool TryParseSolverMode(string? raw, out SolverMode mode)
    {
        if (string.Equals(raw, "expert", StringComparison.OrdinalIgnoreCase))
        {
            mode = SolverMode.Expert;
            return true;
        }
        if (string.Equals(raw, "standard", StringComparison.OrdinalIgnoreCase))
        {
            mode = SolverMode.Standard;
            return true;
        }
        mode = SolverMode.Standard;
        return false;
    }

    private static void ApplyDefaultSolverConfig()
    {
        // Defaults faithfully match Artisan 5.0.3.0 upstream defaults:
        // ExpertSolver + Lookahead 32; StandardSolver + Beam 1024 + Lookahead
        P.Config.MaxPercentage = 100;
        P.Config.SolverCollectibleMode = 3;
        P.Config.MaxIQPrepTouch = 10;
        P.Config.UseSpecialist = false;
        P.Config.UseTricksGood = false;
        P.Config.UseTricksExcellent = false;
        P.Config.StandardMMUses = 0;
        P.Config.StandardMMSteps = 10;
    }

    private static bool HandleLine(string line)
    {
        JsonDocument doc;
        try
        {
            doc = JsonDocument.Parse(line);
        }
        catch (JsonException ex)
        {
            WriteJson(new { ok = false, error = $"invalid_json: {ex.Message}" });
            return true;
        }

        using (doc)
        {
            var root = doc.RootElement;
            if (!root.TryGetProperty("op", out var opEl) || opEl.ValueKind != JsonValueKind.String)
            {
                WriteJson(new { ok = false, error = "missing_op" });
                return true;
            }

            string op = opEl.GetString()!;
            long? reqId = root.TryGetProperty("req_id", out var reqEl) && reqEl.ValueKind == JsonValueKind.Number
                ? reqEl.GetInt64()
                : null;

            try
            {
                switch (op)
                {
                    case "hello":
                        HandleHello(root, reqId);
                        return true;
                    case "episode_start":
                        HandleEpisodeStart(root, reqId);
                        return true;
                    case "step":
                        HandleStep(root, reqId);
                        return true;
                    case "episode_end":
                        HandleEpisodeEnd(root, reqId);
                        return true;
                    case "shutdown":
                        if (reqId.HasValue)
                            WriteJson(new { req_id = reqId.Value, ok = true });
                        else
                            WriteJson(new { ok = true });
                        return false;
                    default:
                        WriteError(reqId, $"unsupported_op:{op}");
                        return true;
                }
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine($"[artisan-adapter] Error handling '{op}': {ex}");
                WriteError(reqId, $"internal_error:{ex.GetType().Name}:{ex.Message}");
                return true;
            }
        }
    }

    private static void ConfigureSolverThreads(int maxThreads)
    {
        int clamped = Math.Max(1, maxThreads);
        if (_configuredThreads == clamped)
            return;

        TaskScheduler scheduler;
        if (clamped == 1)
        {
            scheduler = SolverThreads.Live;
        }
        else
        {
            var ctor = typeof(SolverThreads).GetConstructor(
                BindingFlags.Instance | BindingFlags.NonPublic,
                binder: null,
                types: [typeof(string), typeof(int)],
                modifiers: null);
            if (ctor?.Invoke(["Artisan adapter solver", clamped]) is SolverThreads custom)
            {
                CustomSchedulers.Add(custom);
                scheduler = custom;
            }
            else
            {
                scheduler = SolverThreads.Background;
            }
        }

        ApplyParallelOptions(typeof(ExpertSolverLookahead), "Threads", clamped, scheduler);
        ApplyParallelOptions(typeof(StandardSolverLookahead), "OpenerThreads", clamped, scheduler);
        _configuredThreads = clamped;
    }

    private static void ApplyParallelOptions(Type targetType, string fieldName, int maxDegree, TaskScheduler scheduler)
    {
        var field = targetType.GetField(fieldName, BindingFlags.Static | BindingFlags.NonPublic);
        if (field?.GetValue(null) is ParallelOptions opts)
        {
            opts.MaxDegreeOfParallelism = maxDegree;
            opts.TaskScheduler = scheduler;
        }
    }

    private static void StopCustomSchedulers()
    {
        var stoppingField = typeof(SolverThreads).GetField("_stopping", BindingFlags.Instance | BindingFlags.NonPublic);
        var queueField = typeof(SolverThreads).GetField("_queue", BindingFlags.Instance | BindingFlags.NonPublic);
        foreach (var sched in CustomSchedulers)
        {
            try
            {
                stoppingField?.SetValue(sched, true);
                if (queueField?.GetValue(sched) is { } queue)
                {
                    queue.GetType().GetMethod("CompleteAdding", BindingFlags.Public | BindingFlags.Instance)?.Invoke(queue, null);
                }
            }
            catch
            {
                // Best-effort cleanup on shutdown
            }
        }
        CustomSchedulers.Clear();
    }

    private static void HandleHello(JsonElement root, long? reqId)
    {
        if (!_threadsSpecifiedOnCli
            && root.TryGetProperty("threads", out var thEl)
            && thEl.TryGetInt32(out int helloThreads)
            && helloThreads > 0)
        {
            ConfigureSolverThreads(helloThreads);
        }

        if (root.TryGetProperty("solver_args", out var solverArgs) && solverArgs.ValueKind == JsonValueKind.Object)
        {
            if (!_solverArgSpecifiedOnCli
                && solverArgs.TryGetProperty("solver", out var sEl)
                && sEl.ValueKind == JsonValueKind.String
                && TryParseSolverMode(sEl.GetString(), out var parsedMode))
            {
                _mode = parsedMode;
            }

            if (!_threadsSpecifiedOnCli
                && solverArgs.TryGetProperty("threads", out var saThEl)
                && saThEl.TryGetInt32(out int saThreads)
                && saThreads > 0)
            {
                ConfigureSolverThreads(saThreads);
            }

            if (!_clearCacheSpecifiedOnCli
                && solverArgs.TryGetProperty("clear_cache_on_recipe", out var ccEl)
                && ccEl.ValueKind is JsonValueKind.True or JsonValueKind.False)
            {
                _clearCacheOnRecipe = ccEl.GetBoolean();
            }

            if (solverArgs.TryGetProperty("lookahead", out var laEl)
                && laEl.ValueKind is JsonValueKind.True or JsonValueKind.False)
            {
                bool enabled = laEl.GetBoolean();
                P.Config.StandardSolverLookahead = enabled;
                P.Config.ExpertSolverLookahead = enabled;
            }

            if (solverArgs.TryGetProperty("samples", out var smpEl) && smpEl.TryGetInt32(out int samples) && samples > 0)
                ExpertSolverLookahead.Samples = samples;

            if (solverArgs.TryGetProperty("beam_width", out var bwEl) && bwEl.TryGetInt32(out int bw) && bw > 0)
                StandardSolverPlanner.BeamWidth = bw;

            if (solverArgs.TryGetProperty("replan_width", out var rwEl) && rwEl.TryGetInt32(out int rw) && rw > 0)
                StandardSolverPlanner.ReplanWidth = rw;

            if (solverArgs.TryGetProperty("standard_opener", out var opEl)
                && opEl.ValueKind == JsonValueKind.String
                && Enum.TryParse<StandardOpener>(opEl.GetString(), ignoreCase: true, out var opener))
            {
                P.Config.StandardOpener = opener;
            }

            if (solverArgs.TryGetProperty("use_specialist", out var spEl)
                && spEl.ValueKind is JsonValueKind.True or JsonValueKind.False)
            {
                _useSpecialistOverride = spEl.GetBoolean();
                P.Config.UseSpecialist = _useSpecialistOverride.Value;
            }
        }

        string solverId = _mode == SolverMode.Expert ? "artisan-expert" : "artisan-standard";
        string solverName = _mode == SolverMode.Expert
            ? $"Artisan (ExpertSolver + Lookahead {ExpertSolverLookahead.Samples})"
            : $"Artisan (StandardSolver + Beam {StandardSolverPlanner.BeamWidth} + Lookahead)";

        var capabilities = _mode == SolverMode.Expert
            ? new
            {
                mission_context = false,
                time_budget_aware = false,
                supports_stellar_steady_hand = true,
                supports_material_miracle = "full",
                macro_reads_good_bonus = true,
            }
            : new
            {
                mission_context = false,
                time_budget_aware = false,
                supports_stellar_steady_hand = false,
                supports_material_miracle = "none",
                macro_reads_good_bonus = true,
            };

        if (reqId.HasValue)
        {
            WriteJson(new
            {
                req_id = reqId.Value,
                ok = true,
                solver_id = solverId,
                solver_name = solverName,
                mode = "step",
                device = "cpu",
                supported_actions = ProtocolMapping.CanonicalSupportedActions,
                version = ProtocolMapping.ArtisanVersion,
                capabilities,
            });
        }
        else
        {
            WriteJson(new
            {
                ok = true,
                solver_id = solverId,
                solver_name = solverName,
                mode = "step",
                device = "cpu",
                supported_actions = ProtocolMapping.CanonicalSupportedActions,
                version = ProtocolMapping.ArtisanVersion,
                capabilities,
            });
        }
    }

    private static void HandleEpisodeStart(JsonElement root, long? reqId)
    {
        var sw = Stopwatch.StartNew();

        string episodeId = root.TryGetProperty("episode_id", out var epEl) && epEl.ValueKind == JsonValueKind.String
            ? epEl.GetString()!
            : "default";

        if (!root.TryGetProperty("case", out var caseEl))
        {
            WriteError(reqId, "missing_case");
            return;
        }

        var caseDto = caseEl.Deserialize<CaseDto>(JsonOpts) ?? throw new InvalidOperationException("failed_to_parse_case");
        var craft = ProtocolMapping.BuildCraftState(caseDto);

        // Enforce native Artisan solver support boundaries
        string? unsupportedReason = CheckSupportBoundary(craft);
        if (unsupportedReason != null)
        {
            Episodes.Remove(episodeId);
            WriteJson(new
            {
                req_id = reqId,
                ok = true,
                supported = false,
                reason = unsupportedReason,
            });
            return;
        }

        // Sync P.Config.UseSpecialist with case.crafter.specialist unless explicitly overridden in solver_args
        P.Config.UseSpecialist = _useSpecialistOverride ?? craft.Specialist;

        string recipeKey = BuildRecipeKey(caseDto, craft);
        if (_clearCacheOnRecipe && !string.Equals(_lastRecipeKey, recipeKey, StringComparison.Ordinal))
        {
            StaticCacheCleaner.ClearAll();
            _lastRecipeKey = recipeKey;
        }
        else if (_lastRecipeKey == null)
        {
            _lastRecipeKey = recipeKey;
        }

        Solver solver;
        if (_mode == SolverMode.Expert)
        {
            var expertSolver = new ExpertSolver { Lookahead = P.Config.ExpertSolverLookahead };
            var profile = new ExpertSolverProfiles.ExpertProfile
            {
                ID = 0,
                Name = "AdapterDefault",
                Settings = new ExpertSolverSettings
                {
                    MaxSteadyUses = caseDto.Recipe?.StellarSteadyHandCharges ?? 0,
                    MaxMaterialMiracleUses = caseDto.Recipe?.MaterialMiracleCharges ?? 0,
                },
            };
            expertSolver.SetActiveProfile(profile);
            solver = expertSolver;
        }
        else
        {
            solver = new StandardSolver { Lookahead = P.Config.StandardSolverLookahead };
        }

        Episodes[episodeId] = new EpisodeContext
        {
            EpisodeId = episodeId,
            RecipeKey = recipeKey,
            Craft = craft,
            Solver = solver,
            InitialMaterialMiracleCharges = caseDto.Recipe?.MaterialMiracleCharges ?? 0,
            InitialSteadyHandCharges = caseDto.Recipe?.StellarSteadyHandCharges ?? 0,
            LastProgress = 0,
            LastQuality = craft.InitialQuality,
        };

        sw.Stop();
        WriteJson(new
        {
            req_id = reqId,
            ok = true,
            supported = true,
            prepare_wall_ms = Math.Round(sw.Elapsed.TotalMilliseconds, 3),
        });
    }

    private static string? CheckSupportBoundary(CraftState craft)
    {
        if (_mode == SolverMode.Expert)
        {
            // Strictly follow upstream ExpertSolverDefinition.Flavours(craft)
            var flavours = ExpertDef.Flavours(craft).ToList();
            if (flavours.Count == 0)
                return "non_expert_recipe_not_supported_by_expert_solver";

            string reason = flavours[0].UnsupportedReason;
            if (!string.IsNullOrEmpty(reason))
            {
                if (craft.StatLevel < 90)
                    return "requires_level_90";
                if (!craft.UnlockedManipulation)
                    return "requires_manipulation";
                return reason.ToLowerInvariant().Replace(' ', '_');
            }
            return null;
        }
        else
        {
            // StandardSolver does not support expert recipes
            if (craft.CraftExpert)
                return "expert_recipe_not_supported_by_standard_solver";
            return null;
        }
    }

    private static string BuildRecipeKey(CaseDto caseDto, CraftState craft)
    {
        if (!string.IsNullOrEmpty(caseDto.Id))
            return $"{caseDto.Id}|L{craft.StatLevel}|C{craft.StatCraftsmanship}|Q{craft.StatControl}|CP{craft.StatCP}";
        return $"R{caseDto.RecipeId}|P{craft.CraftProgress}|Q{craft.CraftQualityMax}|D{craft.CraftDurability}|L{craft.StatLevel}|C{craft.StatCraftsmanship}|Q{craft.StatControl}|CP{craft.StatCP}";
    }

    private static void HandleStep(JsonElement root, long? reqId)
    {
        string episodeId = root.TryGetProperty("episode_id", out var epEl) && epEl.ValueKind == JsonValueKind.String
            ? epEl.GetString()!
            : "default";

        if (!Episodes.TryGetValue(episodeId, out var ep))
        {
            WriteError(reqId, $"unknown_episode:{episodeId}");
            return;
        }

        if (!root.TryGetProperty("state", out var stateEl))
        {
            WriteError(reqId, "missing_state");
            return;
        }

        var dto = stateEl.Deserialize<StepStateDto>(JsonOpts) ?? throw new InvalidOperationException("failed_to_parse_state");
        var step = BuildStepState(ep, dto);

        P.Config.UseSpecialist = _useSpecialistOverride ?? ep.Craft.Specialist;

        var sw = Stopwatch.StartNew();
        var rec = ep.Solver.Solve(ep.Craft, step);
        sw.Stop();

        // Preserve ExpertSolver's cross-step mutations and step history faithfully
        ep.ExpertEmergency = step.ExpertEmergency;
        ep.ExpertMiracleTrigger = step.ExpertMiracleTrigger;
        ep.PrevCondition = step.Condition;
        ep.PrevMaterialMiracleActive = step.MaterialMiracleActive;
        ep.LastProgress = step.Progress;
        ep.LastQuality = step.Quality;
        ep.HasPrevStep = true;

        string? actionName = ProtocolMapping.ToProtocolAction(rec.Action, step, ep.Craft);
        if (actionName == null)
        {
            WriteError(reqId, "solver_returned_none");
            return;
        }

        long wallUs = (long)Math.Round(sw.Elapsed.TotalMicroseconds);
        int iterations = _mode == SolverMode.Expert && P.Config.ExpertSolverLookahead && step.Index > 1 && !step.MaterialMiracleActive
            ? ExpertSolverLookahead.Samples
            : 0;

        WriteJson(new
        {
            req_id = reqId,
            ok = true,
            action = actionName,
            solve_wall_us = wallUs,
            iterations,
        });
    }

    private static StepState BuildStepState(EpisodeContext ep, StepStateDto dto)
    {
        var buffs = dto.Buffs ?? new BuffsDto();
        var craft = ep.Craft;
        var cond = ProtocolMapping.ParseCondition(dto.Condition);

        // Keep dto.PreviousAction strictly for history counters / failure detection;
        // PrevComboAction MUST come from authoritative buffs.Combo so non-combo StandardTouch never discounts AdvancedTouch.
        Skills prevAction = ProtocolMapping.ParseAction(dto.PreviousAction);
        Skills prevComboAction = ProtocolMapping.ParseCombo(buffs.Combo);

        if (ep.HasPrevStep)
        {
            if (prevAction == Skills.Observe)
                ep.ObserveCounter++;
            else
                ep.ObserveCounter = 0;

            if (prevAction == Skills.MaterialMiracle)
                ep.MaterialMiraclesUsed++;
            if (prevAction == Skills.SteadyHand)
                ep.SteadyHandsUsed++;
        }
        else
        {
            ep.ObserveCounter = prevAction == Skills.Observe ? 1 : 0;
            ep.MaterialMiraclesUsed = Math.Max(0, ep.InitialMaterialMiracleCharges - dto.MaterialMiracleCharges);
            ep.SteadyHandsUsed = Math.Max(0, ep.InitialSteadyHandCharges - dto.SteadyHandCharges);
        }

        bool prevFailed = false;
        if (ep.HasPrevStep)
        {
            if (prevAction == Skills.RapidSynthesis && dto.Progress == ep.LastProgress)
                prevFailed = true;
            else if (prevAction is Skills.HastyTouch or Skills.DaringTouch && dto.Quality == ep.LastQuality)
                prevFailed = true;
        }

        int quickInnoLeft = craft.Specialist && buffs.QuickInnovationAvailable ? 1 : 0;
        bool mmActive = dto.MaterialMiracleLeft > 0;
        // Protocol `material_miracle_left` is already in seconds (0..=45)
        float mmSecondsLeft = mmActive ? (float)dto.MaterialMiracleLeft : 0f;

        return new StepState
        {
            Index = Math.Max(1, dto.Step),
            Progress = dto.Progress,
            Quality = dto.Quality,
            Durability = dto.Durability,
            RemainingCP = dto.Cp,
            Condition = cond,
            PrevCondition = ep.PrevCondition,
            IQStacks = buffs.InnerQuiet,
            WasteNotLeft = buffs.WasteNot,
            ManipulationLeft = buffs.Manipulation,
            GreatStridesLeft = buffs.GreatStrides,
            InnovationLeft = buffs.Innovation,
            VenerationLeft = buffs.Veneration,
            MuscleMemoryLeft = buffs.MuscleMemory,
            FinalAppraisalLeft = buffs.FinalAppraisal,
            CarefulObservationLeft = craft.Specialist ? buffs.CarefulObservationCharges : 0,
            HeartAndSoulActive = craft.Specialist && buffs.HeartAndSoulActive,
            HeartAndSoulAvailable = craft.Specialist && buffs.HeartAndSoulAvailable,
            PrevActionFailed = prevFailed,
            ExpedienceLeft = buffs.Expedience ? 1 : 0,
            QuickInnoLeft = quickInnoLeft,
            QuickInnoAvailable = quickInnoLeft > 0 && buffs.Innovation == 0,
            TrainedPerfectionAvailable = craft.StatLevel >= Simulator.MinLevel(Skills.TrainedPerfection) && buffs.TrainedPerfectionAvailable,
            TrainedPerfectionActive = buffs.TrainedPerfectionActive,
            PrevComboAction = prevComboAction,
            MaterialMiracleCharges = (uint)Math.Max(0, dto.MaterialMiracleCharges),
            MaterialMiracleActive = mmActive,
            MaterialMiraclesUsed = ep.MaterialMiraclesUsed,
            MaterialMiracleSecondsLeft = mmSecondsLeft,
            PrevMaterialMiracleActive = ep.PrevMaterialMiracleActive,
            ObserveCounter = ep.ObserveCounter,
            ExpertEmergency = ep.ExpertEmergency,
            ExpertMiracleTrigger = ep.ExpertMiracleTrigger,
            SteadyHandCharges = Math.Max(0, dto.SteadyHandCharges),
            SteadyHandLeft = Math.Max(0, dto.SteadyHandLeft),
            SteadyHandsUsed = ep.SteadyHandsUsed,
        };
    }

    private static void HandleEpisodeEnd(JsonElement root, long? reqId)
    {
        if (root.TryGetProperty("episode_id", out var epEl) && epEl.ValueKind == JsonValueKind.String)
            Episodes.Remove(epEl.GetString()!);

        WriteJson(new
        {
            req_id = reqId,
            ok = true,
        });
    }

    private static void WriteError(long? reqId, string message)
    {
        if (reqId.HasValue)
            WriteJson(new { req_id = reqId.Value, ok = false, error = message });
        else
            WriteJson(new { ok = false, error = message });
    }

    private static void WriteJson(object payload)
    {
        Console.Out.WriteLine(JsonSerializer.Serialize(payload, JsonOpts));
        Console.Out.Flush();
    }
}
