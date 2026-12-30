using System.Diagnostics;
using System.Reflection;
using System.Text;
using System.Text.Json;
using Craftimizer.Simulator;
using Craftimizer.Simulator.Actions;
using Craftimizer.Solver;
using SolverClass = Craftimizer.Solver.Solver;

namespace CraftimizerAdapter;

internal enum AdapterMode
{
    Macro,
    Step,
}

internal sealed class AdapterOptions
{
    public AdapterMode Mode { get; set; } = AdapterMode.Step;
    public int BudgetMs { get; set; } = 50;
    public bool HasCliBudgetMs { get; set; }
    public int Threads { get; set; } = 4;
    public bool HasCliThreads { get; set; }
    public int? Iterations { get; set; }
    public bool HasCliIterations { get; set; }
    public int MaxSteps { get; set; } = 60;
    public bool HasCliMaxSteps { get; set; }
    public ulong Seed { get; set; } = 42;
    public bool StrictActions { get; set; } = true;
}

internal sealed class EpisodeContext
{
    public required string EpisodeId { get; init; }
    public required CharacterStats Stats { get; init; }
    public required RecipeInfo Recipe { get; init; }
    public required int StartingQuality { get; init; }
    public required int CaseMaxSteps { get; init; }
    public required ulong EpisodeSeed { get; init; }
    public required ActionType[] ActionPool { get; init; }
    public required SolverConfig BaseConfigTemplate { get; init; }
}

internal static class Program
{
    private const string CraftimizerVersion = "2.11.0.2";

    private static readonly FieldInfo? SolverProgressField =
        typeof(SolverClass).GetField("progress", BindingFlags.Instance | BindingFlags.NonPublic);

    private static readonly JsonWriterOptions WriterOptions = new()
    {
        Indented = false,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
    };

    private static int Main(string[] args)
    {
        var utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
        Console.InputEncoding = utf8NoBom;
        Console.OutputEncoding = utf8NoBom;

        if (!TryParseArgs(args, out var options, out var parseError, out var showHelp))
        {
            if (showHelp)
            {
                PrintUsage();
                return 0;
            }
            Console.Error.WriteLine($"[craftimizer-adapter] {parseError}");
            PrintUsage();
            return 2;
        }

        using var stdout = Console.OpenStandardOutput();
        var episodes = new Dictionary<string, EpisodeContext>(StringComparer.Ordinal);

        string? line;
        while ((line = Console.In.ReadLine()) is not null)
        {
            if (string.IsNullOrWhiteSpace(line))
                continue;

            JsonDocument? doc = null;
            JsonElement? reqId = null;
            try
            {
                doc = JsonDocument.Parse(line);
                var root = doc.RootElement;
                if (root.ValueKind != JsonValueKind.Object)
                {
                    WriteError(stdout, null, "invalid_request: expected JSON object");
                    continue;
                }

                if (root.TryGetProperty("req_id", out var reqIdEl))
                    reqId = reqIdEl.Clone();

                if (!root.TryGetProperty("op", out var opEl) || opEl.ValueKind != JsonValueKind.String)
                {
                    WriteError(stdout, reqId, "missing_op");
                    continue;
                }

                var op = opEl.GetString()!;
                switch (op)
                {
                    case "hello":
                        HandleHello(stdout, root, reqId, options);
                        break;
                    case "solve_macro":
                        HandleSolveMacro(stdout, root, reqId, options);
                        break;
                    case "episode_start":
                        HandleEpisodeStart(stdout, root, reqId, options, episodes);
                        break;
                    case "step":
                        HandleStep(stdout, root, reqId, options, episodes);
                        break;
                    case "episode_end":
                        HandleEpisodeEnd(stdout, root, reqId, episodes);
                        break;
                    case "shutdown":
                        WriteJson(stdout, w =>
                        {
                            w.WriteStartObject();
                            WriteOptionalReqId(w, reqId);
                            w.WriteBoolean("ok", true);
                            w.WriteEndObject();
                        });
                        return 0;
                    default:
                        WriteError(stdout, reqId, $"unknown_op:{op}");
                        break;
                }
            }
            catch (JsonException ex)
            {
                Console.Error.WriteLine($"[craftimizer-adapter] JSON parse error: {ex.Message}");
                WriteError(stdout, reqId, $"json_parse_error:{ex.Message}");
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine($"[craftimizer-adapter] Unhandled error: {ex}");
                WriteError(stdout, reqId, $"internal_error:{ex.GetType().Name}:{ex.Message}");
            }
            finally
            {
                doc?.Dispose();
            }
        }

        return 0;
    }

    private static void HandleHello(Stream stdout, JsonElement root, JsonElement? reqId, AdapterOptions options)
    {
        if (TryGetInt(root, "threads", out var helloThreads) && helloThreads > 0 && !options.HasCliThreads)
            options.Threads = helloThreads;

        if (TryGetInt(root, "budget_ms", out var helloBudgetMs) && helloBudgetMs > 0 && !options.HasCliBudgetMs)
            options.BudgetMs = helloBudgetMs;

        if (TryGetInt(root, "max_sims", out var helloMaxSims) && helloMaxSims > 0 && !options.HasCliIterations)
            options.Iterations = helloMaxSims;

        if (TryGetUInt64Seed(root, "seed", out var helloSeed))
            options.Seed = helloSeed;

        if (root.TryGetProperty("solver_args", out var solverArgs) && solverArgs.ValueKind == JsonValueKind.Object)
        {
            if (TryGetInt(solverArgs, "iterations", out var argIter) && argIter > 0 && !options.HasCliIterations)
                options.Iterations = argIter;
            if (TryGetInt(solverArgs, "max_steps", out var argMaxSteps) && argMaxSteps > 0 && !options.HasCliMaxSteps)
                options.MaxSteps = argMaxSteps;
            if (TryGetInt(solverArgs, "budget_ms", out var argBudget) && argBudget > 0 && !options.HasCliBudgetMs)
                options.BudgetMs = argBudget;
            if (TryGetInt(solverArgs, "threads", out var argThreads) && argThreads > 0 && !options.HasCliThreads)
                options.Threads = argThreads;
            if (TryGetBool(solverArgs, "strict_actions", out var argStrict))
                options.StrictActions = argStrict;
        }

        var solverId = options.Mode == AdapterMode.Macro ? "craftimizer-macro" : "craftimizer-step";
        var solverName = options.Mode == AdapterMode.Macro
            ? "Craftimizer (StepwiseGenetic)"
            : "Craftimizer (NextActionForked)";
        var modeStr = options.Mode == AdapterMode.Macro ? "macro" : "step";
        var supportedActions = GetSupportedProtocolActions(options.Mode);

        WriteJson(stdout, w =>
        {
            w.WriteStartObject();
            WriteOptionalReqId(w, reqId);
            w.WriteBoolean("ok", true);
            w.WriteString("solver_id", solverId);
            w.WriteString("solver_name", solverName);
            w.WriteString("mode", modeStr);
            w.WriteString("device", "cpu");
            w.WritePropertyName("supported_actions");
            w.WriteStartArray();
            foreach (var actionName in supportedActions)
                w.WriteStringValue(actionName);
            w.WriteEndArray();
            w.WriteString("version", CraftimizerVersion);
            w.WritePropertyName("capabilities");
            w.WriteStartObject();
            w.WriteBoolean("mission_context", false);
            w.WriteBoolean("time_budget_aware", false);
            w.WriteBoolean("supports_stellar_steady_hand", false);
            w.WriteString("supports_material_miracle", "none");
            w.WriteBoolean("macro_reads_good_bonus", false);
            w.WriteEndObject();
            w.WriteEndObject();
        });
    }

    private static void HandleSolveMacro(Stream stdout, JsonElement root, JsonElement? reqId, AdapterOptions options)
    {
        if (options.Mode != AdapterMode.Macro)
        {
            WriteError(stdout, reqId, "mode_mismatch: adapter started in step mode");
            return;
        }

        if (!root.TryGetProperty("case", out var caseEl) || caseEl.ValueKind != JsonValueKind.Object)
        {
            WriteError(stdout, reqId, "missing_case");
            return;
        }

        var (stats, recipe, startingQuality, caseMaxSteps, recipeId) = ParseCase(caseEl);

        int? reqBudgetMs = TryGetInt(root, "budget_ms", out var rb) && rb > 0 ? rb : null;
        var effectiveTimeoutMs = reqBudgetMs ?? (options.HasCliBudgetMs ? options.BudgetMs : 60_000);
        var effectiveThreads = Math.Max(1, options.Threads);
        var effectiveMaxSteps = options.HasCliMaxSteps
            ? Math.Max(1, options.MaxSteps)
            : Math.Max(options.MaxSteps, caseMaxSteps);

        var forkCount = Math.Max(effectiveThreads, 32);
        var iterations = options.Iterations ?? 100_000;
        if (iterations < forkCount)
            forkCount = Math.Max(1, iterations);
        var furcatedActionCount = Math.Max(1, forkCount / 2);
        var maxIterations = options.Iterations.HasValue
            ? Math.Max(iterations, Math.Min(1_500_000, iterations * 15))
            : 1_500_000;

        var actionPool = BuildActionPool(SolverConfig.DeterministicActionPool, stats.IsSpecialist);
        var config = new SolverConfig
        {
            Algorithm = SolverAlgorithm.StepwiseGenetic,
            Iterations = iterations,
            MaxIterations = maxIterations,
            MaxStepCount = effectiveMaxSteps,
            MaxRolloutStepCount = Math.Max(99, effectiveMaxSteps + 10),
            ForkCount = forkCount,
            FurcatedActionCount = furcatedActionCount,
            MaxThreadCount = effectiveThreads,
            StrictActions = options.StrictActions,
            ActionPool = actionPool,
        };

        var seed = FoldSeed(MixSeed(options.Seed, (ulong)recipeId));
        var input = new SimulationInput(stats, recipe, startingQuality, seed);
        var initialState = new SimulationState(input);

        long totalIterations = 0;
        var timedOut = false;
        SolverSolution? solution = null;

        var sw = Stopwatch.StartNew();
        using var cts = effectiveTimeoutMs > 0
            ? new CancellationTokenSource(TimeSpan.FromMilliseconds(effectiveTimeoutMs))
            : new CancellationTokenSource();

        try
        {
            using var solver = new SolverClass(config, initialState) { Token = cts.Token };
            solver.OnLog += _ => Interlocked.Add(ref totalIterations, Math.Max(0, solver.ProgressValue));
            solver.Start();
            solution = solver.GetSafeTask().GetAwaiter().GetResult();
            if (solution is null && cts.IsCancellationRequested)
            {
                timedOut = true;
                var partialProgress = ReadSolverRawProgress(solver);
                if (partialProgress > 0)
                    Interlocked.Add(ref totalIterations, partialProgress);
            }
        }
        catch (OperationCanceledException)
        {
            timedOut = true;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"[craftimizer-adapter] StepwiseGenetic exception: {ex.Message}");
            solution = null;
        }
        sw.Stop();

        var actions = new List<string>();
        if (solution is { Actions: { Count: > 0 } rawActions })
        {
            foreach (var rawAction in rawActions)
            {
                foreach (var expanded in SanitizeCombo(rawAction))
                    actions.Add(ToProtocolActionName(expanded));
            }
        }

        WriteJson(stdout, w =>
        {
            w.WriteStartObject();
            WriteOptionalReqId(w, reqId);
            w.WriteBoolean("ok", true);
            w.WriteBoolean("supported", true);
            w.WritePropertyName("actions");
            w.WriteStartArray();
            foreach (var act in actions)
                w.WriteStringValue(act);
            w.WriteEndArray();
            w.WriteNumber("solve_wall_ms", Math.Round(sw.Elapsed.TotalMilliseconds, 3));
            w.WriteNumber("iterations", totalIterations);
            if (timedOut)
            {
                w.WriteBoolean("timed_out", true);
                w.WriteBoolean("truncated", true);
                w.WriteString("reason", "timeout");
            }
            else if (actions.Count == 0)
            {
                w.WriteString("reason", "no_solution");
            }
            w.WriteEndObject();
        });
    }

    private static void HandleEpisodeStart(
        Stream stdout,
        JsonElement root,
        JsonElement? reqId,
        AdapterOptions options,
        Dictionary<string, EpisodeContext> episodes)
    {
        if (options.Mode != AdapterMode.Step)
        {
            WriteError(stdout, reqId, "mode_mismatch: adapter started in macro mode");
            return;
        }

        var sw = Stopwatch.StartNew();
        if (!root.TryGetProperty("episode_id", out var epIdEl) || epIdEl.ValueKind != JsonValueKind.String)
        {
            WriteError(stdout, reqId, "missing_episode_id");
            return;
        }
        var episodeId = epIdEl.GetString()!;

        if (!root.TryGetProperty("case", out var caseEl) || caseEl.ValueKind != JsonValueKind.Object)
        {
            WriteError(stdout, reqId, "missing_case");
            return;
        }

        var (stats, recipe, startingQuality, caseMaxSteps, recipeId) = ParseCase(caseEl);
        var episodeSeed = TryGetUInt64Seed(root, "episode_seed", out var es)
            ? es
            : MixSeed(options.Seed, (ulong)recipeId);

        var actionPool = BuildActionPool(SolverConfig.RandomizedActionPool, stats.IsSpecialist);
        var iterationsCfg = options.Iterations ?? 1_000_000;
        var effectiveThreads = Math.Max(1, options.Threads);
        var baseMaxSteps = options.HasCliMaxSteps
            ? Math.Max(1, options.MaxSteps)
            : Math.Max(options.MaxSteps, caseMaxSteps);
        var baseConfigTemplate = new SolverConfig
        {
            Algorithm = SolverAlgorithm.NextActionForked,
            Iterations = iterationsCfg,
            MaxIterations = Math.Max(iterationsCfg, 1_500_000),
            MaxTimeMs = options.BudgetMs,
            MaxStepCount = baseMaxSteps,
            MaxRolloutStepCount = Math.Max(99, baseMaxSteps + 10),
            MaxThreadCount = effectiveThreads,
            PruneActionCount = effectiveThreads,
            StrictActions = options.StrictActions,
            ActionPool = actionPool,
        };

        episodes[episodeId] = new EpisodeContext
        {
            EpisodeId = episodeId,
            Stats = stats,
            Recipe = recipe,
            StartingQuality = startingQuality,
            CaseMaxSteps = caseMaxSteps,
            EpisodeSeed = episodeSeed,
            ActionPool = actionPool,
            BaseConfigTemplate = baseConfigTemplate,
        };
        sw.Stop();

        WriteJson(stdout, w =>
        {
            w.WriteStartObject();
            WriteOptionalReqId(w, reqId);
            w.WriteBoolean("ok", true);
            w.WriteBoolean("supported", true);
            w.WriteNumber("prepare_wall_ms", Math.Round(sw.Elapsed.TotalMilliseconds, 3));
            w.WriteEndObject();
        });
    }

    private static void HandleStep(
        Stream stdout,
        JsonElement root,
        JsonElement? reqId,
        AdapterOptions options,
        Dictionary<string, EpisodeContext> episodes)
    {
        if (options.Mode != AdapterMode.Step)
        {
            WriteError(stdout, reqId, "mode_mismatch: adapter started in macro mode");
            return;
        }

        if (!root.TryGetProperty("episode_id", out var epIdEl) || epIdEl.ValueKind != JsonValueKind.String)
        {
            WriteError(stdout, reqId, "missing_episode_id");
            return;
        }
        var episodeId = epIdEl.GetString()!;

        if (!episodes.TryGetValue(episodeId, out var ctx))
        {
            WriteError(stdout, reqId, $"unknown_episode_id:{episodeId}");
            return;
        }

        if (!root.TryGetProperty("state", out var stateEl) || stateEl.ValueKind != JsonValueKind.Object)
        {
            WriteError(stdout, reqId, "missing_state");
            return;
        }

        var reqBudgetMs = TryGetInt(root, "budget_ms", out var rb) && rb >= 0 ? rb : (int?)null;
        var effectiveBudgetMs = reqBudgetMs ?? options.BudgetMs;
        if (!reqBudgetMs.HasValue && !options.HasCliBudgetMs && options.HasCliIterations)
            effectiveBudgetMs = 0;

        var effectiveThreads = Math.Max(1, options.Threads);
        var baseMaxSteps = options.HasCliMaxSteps
            ? Math.Max(1, options.MaxSteps)
            : Math.Max(options.MaxSteps, ctx.CaseMaxSteps);

        var stepNumber = TryGetInt(stateEl, "step", out var sn) ? sn : 1;
        var stepCount0Based = Math.Max(0, stepNumber - 1);

        // Ensure MaxStepCount does not prematurely trigger MaxActionCountReached if episode continues
        // past default horizon while still within the benchmark case's max_steps.
        var effectiveMaxSteps = baseMaxSteps;
        if (ctx.CaseMaxSteps > effectiveMaxSteps && stepCount0Based + 1 >= effectiveMaxSteps)
            effectiveMaxSteps = Math.Min(ctx.CaseMaxSteps, stepCount0Based + 16);

        var stepSeed = FoldSeed(MixSeed(ctx.EpisodeSeed, (ulong)stepNumber));
        var simInput = new SimulationInput(ctx.Stats, ctx.Recipe, ctx.StartingQuality, stepSeed);
        var simState = BuildSimulationState(simInput, stateEl, stepCount0Based);

        var effectiveIterations = options.Iterations ?? 100_000;
        var tpl = ctx.BaseConfigTemplate;
        var config = (effectiveBudgetMs == tpl.MaxTimeMs
                      && effectiveMaxSteps == tpl.MaxStepCount
                      && effectiveThreads == tpl.MaxThreadCount
                      && effectiveIterations == tpl.Iterations
                      && options.StrictActions == tpl.StrictActions)
            ? tpl
            : tpl with
            {
                Iterations = effectiveIterations,
                MaxTimeMs = effectiveBudgetMs,
                MaxStepCount = effectiveMaxSteps,
                MaxRolloutStepCount = Math.Max(99, effectiveMaxSteps + 10),
                MaxThreadCount = effectiveThreads,
                PruneActionCount = effectiveThreads,
                StrictActions = options.StrictActions,
                ActionPool = ctx.ActionPool,
            };

        // Safety wall-clock cap generous enough for NextActionForked's own MaxTimeMs + TrimRotation finalize phase.
        var safetyTimeoutMs = effectiveBudgetMs > 0
            ? Math.Max(effectiveBudgetMs * 4 + 2000, 5000)
            : 60_000;

        string? chosenAction = null;
        long totalIterations = 0;
        var timedOut = false;

        var sw = Stopwatch.StartNew();
        using var cts = new CancellationTokenSource(TimeSpan.FromMilliseconds(safetyTimeoutMs));
        try
        {
            using var solver = new SolverClass(config, simState) { Token = cts.Token };
            solver.Start();
            var sol = solver.GetSafeTask().GetAwaiter().GetResult();
            totalIterations = ReadSolverRawProgress(solver);

            if (sol is { Actions: { Count: > 0 } rawActions })
            {
                foreach (var expanded in SanitizeCombo(rawActions[0]))
                {
                    chosenAction = ToProtocolActionName(expanded);
                    break;
                }
            }
            else if (cts.IsCancellationRequested)
            {
                timedOut = true;
            }
        }
        catch (OperationCanceledException)
        {
            timedOut = true;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine($"[craftimizer-adapter] NextActionForked exception at step {stepNumber}: {ex.Message}");
            chosenAction = null;
        }
        sw.Stop();

        var solveWallUs = (long)Math.Round(sw.Elapsed.TotalMicroseconds);

        WriteJson(stdout, w =>
        {
            w.WriteStartObject();
            WriteOptionalReqId(w, reqId);
            w.WriteBoolean("ok", true);
            if (chosenAction is not null)
                w.WriteString("action", chosenAction);
            else
                w.WriteNull("action");
            w.WriteNumber("solve_wall_us", solveWallUs);
            w.WriteNumber("iterations", totalIterations);
            if (timedOut)
            {
                w.WriteBoolean("timed_out", true);
                w.WriteBoolean("truncated", true);
                w.WriteString("reason", "timeout");
            }
            else if (chosenAction is null)
            {
                w.WriteString("reason", "no_action");
            }
            w.WriteEndObject();
        });
    }

    private static void HandleEpisodeEnd(
        Stream stdout,
        JsonElement root,
        JsonElement? reqId,
        Dictionary<string, EpisodeContext> episodes)
    {
        if (root.TryGetProperty("episode_id", out var epIdEl) && epIdEl.ValueKind == JsonValueKind.String)
            episodes.Remove(epIdEl.GetString()!);

        WriteJson(stdout, w =>
        {
            w.WriteStartObject();
            WriteOptionalReqId(w, reqId);
            w.WriteBoolean("ok", true);
            w.WriteEndObject();
        });
    }

    private static (CharacterStats Stats, RecipeInfo Recipe, int StartingQuality, int CaseMaxSteps, int RecipeId) ParseCase(JsonElement caseEl)
    {
        var recipeEl = caseEl.TryGetProperty("recipe", out var r) && r.ValueKind == JsonValueKind.Object ? r : caseEl;
        var crafterEl = caseEl.TryGetProperty("crafter", out var c) && c.ValueKind == JsonValueKind.Object
            ? c
            : throw new ArgumentException("case.crafter object is required");

        var cp = TryGetInt(crafterEl, "max_cp", out var maxCp) ? maxCp
            : TryGetInt(crafterEl, "cp", out var plainCp) ? plainCp
            : 0;

        var stats = new CharacterStats
        {
            Craftsmanship = GetIntOrDefault(crafterEl, "craftsmanship", 0),
            Control = GetIntOrDefault(crafterEl, "control", 0),
            CP = cp,
            Level = GetIntOrDefault(crafterEl, "level", 100),
            CanUseManipulation = GetBoolOrDefault(crafterEl, "manipulation", false),
            IsSpecialist = GetBoolOrDefault(crafterEl, "specialist", false),
            HasSplendorousBuff = GetBoolOrDefault(crafterEl, "splendorous_good_bonus", false),
        };

        var maxDurability = TryGetInt(recipeEl, "max_durability", out var md) ? md
            : GetIntOrDefault(recipeEl, "durability", 80);
        var maxQuality = GetIntOrDefault(recipeEl, "max_quality", 0);
        var maxProgress = GetIntOrDefault(recipeEl, "max_progress", 0);
        var targetQuality = TryGetInt(recipeEl, "target_quality", out var tq) && tq > 0 && tq < maxQuality
            ? tq
            : (int?)null;

        var condFlagInt = GetIntOrDefault(recipeEl, "conditions_flag", 0b1111);
        if (condFlagInt <= 0)
            condFlagInt = 0b1111;

        var recipe = new RecipeInfo
        {
            IsExpert = GetBoolOrDefault(recipeEl, "is_expert", false),
            ClassJobLevel = GetIntOrDefault(recipeEl, "class_job_level", stats.Level),
            ConditionsFlag = (ushort)(condFlagInt & 0xFFFF),
            MaxDurability = maxDurability,
            MaxQuality = maxQuality,
            MaxProgress = maxProgress,
            CollectableTargetQuality = targetQuality,
            QualityModifier = GetIntOrDefault(recipeEl, "quality_modifier", 100),
            QualityDivider = Math.Max(1, GetIntOrDefault(recipeEl, "quality_divider", 100)),
            ProgressModifier = GetIntOrDefault(recipeEl, "progress_modifier", 100),
            ProgressDivider = Math.Max(1, GetIntOrDefault(recipeEl, "progress_divider", 100)),
        };

        var startingQuality = GetIntOrDefault(recipeEl, "initial_quality", 0);
        var caseMaxSteps = GetIntOrDefault(caseEl, "max_steps", 0);
        var recipeId = GetIntOrDefault(caseEl, "recipe_id", 0);

        return (stats, recipe, startingQuality, caseMaxSteps, recipeId);
    }

    private static SimulationState BuildSimulationState(SimulationInput input, JsonElement stateEl, int stepCount0Based)
    {
        var simState = new SimulationState(input)
        {
            StepCount = stepCount0Based,
            ActionCount = stepCount0Based,
            Durability = GetIntOrDefault(stateEl, "durability", input.Recipe.MaxDurability),
            Progress = GetIntOrDefault(stateEl, "progress", 0),
            Quality = GetIntOrDefault(stateEl, "quality", input.StartingQuality),
            CP = GetIntOrDefault(stateEl, "cp", input.Stats.CP),
            Condition = ParseCondition(GetStringOrDefault(stateEl, "condition", "Normal")),
        };

        if (stateEl.TryGetProperty("buffs", out var buffsEl) && buffsEl.ValueKind == JsonValueKind.Object)
        {
            var wasteNotTurns = Math.Clamp(GetIntOrDefault(buffsEl, "waste_not", 0), 0, 255);
            var effects = new Effects
            {
                InnerQuiet = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "inner_quiet", 0), 0, 10),
                WasteNot = wasteNotTurns is > 0 and <= 4 ? (byte)wasteNotTurns : (byte)0,
                WasteNot2 = wasteNotTurns > 4 ? (byte)wasteNotTurns : (byte)0,
                Innovation = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "innovation", 0), 0, 255),
                Veneration = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "veneration", 0), 0, 255),
                GreatStrides = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "great_strides", 0), 0, 255),
                MuscleMemory = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "muscle_memory", 0), 0, 255),
                Manipulation = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "manipulation", 0), 0, 255),
                FinalAppraisal = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "final_appraisal", 0), 0, 255),
                Expedience = (byte)(GetBoolOrDefault(buffsEl, "expedience", false) ? 1 : 0),
                TrainedPerfection = GetBoolOrDefault(buffsEl, "trained_perfection_active", false),
                HeartAndSoul = GetBoolOrDefault(buffsEl, "heart_and_soul_active", false),
            };

            var carefulObsCharges = Math.Clamp(GetIntOrDefault(buffsEl, "careful_observation_charges", 3), 0, 3);
            var actionStates = new ActionStates
            {
                Combo = ParseCombo(GetStringOrDefault(buffsEl, "combo", "None")),
                CarefulObservationCount = (byte)(3 - carefulObsCharges),
                UsedHeartAndSoul = !GetBoolOrDefault(buffsEl, "heart_and_soul_available", true),
                UsedQuickInnovation = !GetBoolOrDefault(buffsEl, "quick_innovation_available", true),
                UsedTrainedPerfection = !GetBoolOrDefault(buffsEl, "trained_perfection_available", true),
            };

            simState.ActiveEffects = effects;
            simState.ActionStates = actionStates;
        }

        return simState;
    }

    private static Condition ParseCondition(string? name) =>
        name?.Trim().ToLowerInvariant() switch
        {
            "normal" or null or "" => Condition.Normal,
            "good" => Condition.Good,
            "excellent" => Condition.Excellent,
            "poor" => Condition.Poor,
            "centered" => Condition.Centered,
            "sturdy" => Condition.Sturdy,
            "pliant" => Condition.Pliant,
            "malleable" => Condition.Malleable,
            "primed" => Condition.Primed,
            "goodomen" or "good_omen" => Condition.GoodOmen,
            "robust" => Condition.Robust,
            _ => Condition.Normal,
        };

    private static ActionProc ParseCombo(string? name) =>
        name?.Trim().ToLowerInvariant() switch
        {
            "none" or null or "" => ActionProc.None,
            // Protocol ExpertCombo: "BasicTouch" means BasicTouch was just used (next: StandardTouch/RefinedTouch)
            "basictouch" or "basic_touch" or "usedbasictouch" or "used_basic_touch" => ActionProc.UsedBasicTouch,
            // Protocol ExpertCombo: "StandardTouch" (or Observe) means next AdvancedTouch is combo'd
            "standardtouch" or "standard_touch" or "advancedtouch" or "advanced_touch" or "observe" or "observed" => ActionProc.AdvancedTouch,
            _ => ActionProc.None,
        };

    private static IEnumerable<ActionType> SanitizeCombo(ActionType action)
    {
        if (action.Base() is BaseComboAction combo)
        {
            foreach (var a in SanitizeCombo(combo.ActionTypeA))
                yield return a;
            foreach (var b in SanitizeCombo(combo.ActionTypeB))
                yield return b;
        }
        else
        {
            yield return action;
        }
    }

    private static string ToProtocolActionName(ActionType action) =>
        action switch
        {
            ActionType.MastersMend => "MasterMend",
            ActionType.WasteNot2 => "WasteNot2",
            _ => action.ToString() switch
            {
                "MastersMend" => "MasterMend",
                "WasteNotII" => "WasteNot2",
                var s => s,
            },
        };

    private static string[] GetSupportedProtocolActions(AdapterMode mode)
    {
        var pool = mode == AdapterMode.Macro
            ? SolverConfig.DeterministicActionPool
            : SolverConfig.RandomizedActionPool;

        var set = new HashSet<string>(StringComparer.Ordinal);
        foreach (var act in pool)
        {
            foreach (var expanded in SanitizeCombo(act))
                set.Add(ToProtocolActionName(expanded));
        }
        var list = set.ToList();
        list.Sort(StringComparer.Ordinal);
        return list.ToArray();
    }

    private static ActionType[] BuildActionPool(ActionType[] basePool, bool isSpecialist) =>
        isSpecialist
            ? basePool
            : [.. basePool.Where(a => !SolverConfig.SpecialistActions.Contains(a))];

    private static long ReadSolverRawProgress(SolverClass solver)
    {
        if (SolverProgressField?.GetValue(solver) is int raw)
            return Math.Max(0, raw);
        return Math.Max(0, solver.ProgressValue);
    }

    private static ulong MixSeed(ulong a, ulong b)
    {
        var z = a ^ (b * 0x9E3779B97F4A7C15UL);
        z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9UL;
        z = (z ^ (z >> 27)) * 0x94D049BB133111EBUL;
        return z ^ (z >> 31);
    }

    private static int FoldSeed(ulong seed) =>
        unchecked((int)(seed ^ (seed >> 32)));

    private static void WriteError(Stream stdout, JsonElement? reqId, string error)
    {
        WriteJson(stdout, w =>
        {
            w.WriteStartObject();
            WriteOptionalReqId(w, reqId);
            w.WriteBoolean("ok", false);
            w.WriteString("error", error);
            w.WriteEndObject();
        });
    }

    private static void WriteOptionalReqId(Utf8JsonWriter w, JsonElement? reqId)
    {
        if (reqId is { } id)
        {
            w.WritePropertyName("req_id");
            id.WriteTo(w);
        }
    }

    private static void WriteJson(Stream stdout, Action<Utf8JsonWriter> writeAction)
    {
        using var ms = new MemoryStream(256);
        using (var writer = new Utf8JsonWriter(ms, WriterOptions))
        {
            writeAction(writer);
            writer.Flush();
        }
        ms.WriteByte((byte)'\n');
        stdout.Write(ms.GetBuffer(), 0, (int)ms.Length);
        stdout.Flush();
    }

    private static bool TryParseArgs(string[] args, out AdapterOptions options, out string error, out bool showHelp)
    {
        options = new AdapterOptions();
        error = string.Empty;
        showHelp = false;

        for (var i = 0; i < args.Length; i++)
        {
            var arg = args[i];
            if (arg is "-h" or "--help")
            {
                showHelp = true;
                return false;
            }

            string key;
            string? val = null;
            var eqIdx = arg.IndexOf('=');
            if (eqIdx > 0 && arg.StartsWith("--", StringComparison.Ordinal))
            {
                key = arg[..eqIdx];
                val = arg[(eqIdx + 1)..];
            }
            else
            {
                key = arg;
            }

            string NextValue()
            {
                if (val is not null)
                    return val;
                if (i + 1 >= args.Length)
                    throw new ArgumentException($"Missing value for {key}");
                return args[++i];
            }

            try
            {
                switch (key)
                {
                    case "--mode":
                    {
                        var modeVal = NextValue().Trim().ToLowerInvariant();
                        options.Mode = modeVal switch
                        {
                            "macro" => AdapterMode.Macro,
                            "step" => AdapterMode.Step,
                            _ => throw new ArgumentException($"Invalid --mode '{modeVal}' (expected 'macro' or 'step')")
                        };
                        break;
                    }
                    case "--budget-ms":
                    {
                        var raw = NextValue();
                        if (!int.TryParse(raw, out var ms) || ms < 0)
                            throw new ArgumentException($"Invalid --budget-ms '{raw}'");
                        options.BudgetMs = ms;
                        options.HasCliBudgetMs = true;
                        break;
                    }
                    case "--threads":
                    {
                        var raw = NextValue();
                        if (!int.TryParse(raw, out var t) || t <= 0)
                            throw new ArgumentException($"Invalid --threads '{raw}'");
                        options.Threads = t;
                        options.HasCliThreads = true;
                        break;
                    }
                    case "--iterations":
                    {
                        var raw = NextValue();
                        if (!int.TryParse(raw, out var it) || it <= 0)
                            throw new ArgumentException($"Invalid --iterations '{raw}'");
                        options.Iterations = it;
                        options.HasCliIterations = true;
                        break;
                    }
                    case "--max-steps":
                    {
                        var raw = NextValue();
                        if (!int.TryParse(raw, out var ms) || ms <= 0)
                            throw new ArgumentException($"Invalid --max-steps '{raw}'");
                        options.MaxSteps = ms;
                        options.HasCliMaxSteps = true;
                        break;
                    }
                    case "--seed":
                    {
                        var raw = NextValue();
                        if (!ulong.TryParse(raw, out var u))
                        {
                            if (!long.TryParse(raw, out var l))
                                throw new ArgumentException($"Invalid --seed '{raw}'");
                            u = unchecked((ulong)l);
                        }
                        options.Seed = u;
                        break;
                    }
                    case "--strict-actions":
                    {
                        var raw = NextValue();
                        if (!bool.TryParse(raw, out var b))
                            throw new ArgumentException($"Invalid --strict-actions '{raw}'");
                        options.StrictActions = b;
                        break;
                    }
                    default:
                        error = $"Unknown argument: {arg}";
                        return false;
                }
            }
            catch (ArgumentException ex)
            {
                error = ex.Message;
                return false;
            }
        }

        return true;
    }

    private static void PrintUsage()
    {
        Console.Error.WriteLine("Usage: CraftimizerAdapter [--mode macro|step] [--budget-ms N] [--threads N] [--iterations N] [--max-steps N] [--seed N] [--strict-actions true|false]");
    }

    private static bool TryGetInt(JsonElement obj, string prop, out int value)
    {
        value = 0;
        if (!obj.TryGetProperty(prop, out var el))
            return false;
        if (el.ValueKind == JsonValueKind.Number)
        {
            if (el.TryGetInt32(out value))
                return true;
            if (el.TryGetDouble(out var d))
            {
                value = (int)Math.Round(d);
                return true;
            }
        }
        return false;
    }

    private static int GetIntOrDefault(JsonElement obj, string prop, int fallback) =>
        TryGetInt(obj, prop, out var v) ? v : fallback;

    private static bool TryGetUInt64Seed(JsonElement obj, string prop, out ulong value)
    {
        value = 0;
        if (!obj.TryGetProperty(prop, out var el) || el.ValueKind != JsonValueKind.Number)
            return false;
        if (el.TryGetUInt64(out value))
            return true;
        if (el.TryGetInt64(out var signed))
        {
            value = unchecked((ulong)signed);
            return true;
        }
        return false;
    }

    private static bool TryGetBool(JsonElement obj, string prop, out bool value)
    {
        value = false;
        if (!obj.TryGetProperty(prop, out var el))
            return false;
        if (el.ValueKind == JsonValueKind.True)
        {
            value = true;
            return true;
        }
        if (el.ValueKind == JsonValueKind.False)
        {
            value = false;
            return true;
        }
        return false;
    }

    private static bool GetBoolOrDefault(JsonElement obj, string prop, bool fallback) =>
        TryGetBool(obj, prop, out var v) ? v : fallback;

    private static string? GetStringOrDefault(JsonElement obj, string prop, string? fallback) =>
        obj.TryGetProperty(prop, out var el) && el.ValueKind == JsonValueKind.String
            ? el.GetString()
            : fallback;
}
