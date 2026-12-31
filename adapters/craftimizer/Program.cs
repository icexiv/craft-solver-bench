using System.Buffers;
using System.Diagnostics;
using System.Linq.Expressions;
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
    private const int DefaultStepIterations = 100_000;

    private static readonly Func<SolverClass, int>? SolverProgressGetter = CompileProgressGetter();
    private static readonly string[] ProtocolActionNames = BuildProtocolActionNames();

    private static readonly JsonWriterOptions WriterOptions = new()
    {
        Indented = false,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
    };

    private static readonly ArrayBufferWriter<byte> OutputBuffer = new(512);
    private static readonly Utf8JsonWriter OutputWriter = new(OutputBuffer, WriterOptions);
    private static CancellationTokenSource _stepCts = new();

    private static Func<SolverClass, int>? CompileProgressGetter()
    {
        var field = typeof(SolverClass).GetField("progress", BindingFlags.Instance | BindingFlags.NonPublic);
        if (field is null || field.FieldType != typeof(int))
            return null;
        var param = Expression.Parameter(typeof(SolverClass), "solver");
        var access = Expression.Field(param, field);
        return Expression.Lambda<Func<SolverClass, int>>(access, param).Compile();
    }

    private static string[] BuildProtocolActionNames()
    {
        var values = Enum.GetValues<ActionType>();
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
                ActionType.MastersMend => "MasterMend",
                ActionType.WasteNot2 => "WasteNot2",
                _ => v.ToString() switch
                {
                    "MastersMend" => "MasterMend",
                    "WasteNotII" => "WasteNot2",
                    var s => s,
                },
            };
        }
        return table;
    }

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

        try
        {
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

                    if (root.TryGetProperty("req_id"u8, out var reqIdEl))
                        reqId = reqIdEl;

                    if (!root.TryGetProperty("op"u8, out var opEl) || opEl.ValueKind != JsonValueKind.String)
                    {
                        WriteError(stdout, reqId, "missing_op");
                        continue;
                    }

                    if (opEl.ValueEquals("step"u8))
                    {
                        HandleStep(stdout, root, reqId, options, episodes);
                    }
                    else if (opEl.ValueEquals("episode_start"u8))
                    {
                        HandleEpisodeStart(stdout, root, reqId, options, episodes);
                    }
                    else if (opEl.ValueEquals("episode_end"u8))
                    {
                        HandleEpisodeEnd(stdout, root, reqId, episodes);
                    }
                    else if (opEl.ValueEquals("hello"u8))
                    {
                        HandleHello(stdout, root, reqId, options);
                    }
                    else if (opEl.ValueEquals("solve_macro"u8))
                    {
                        HandleSolveMacro(stdout, root, reqId, options);
                    }
                    else if (opEl.ValueEquals("shutdown"u8))
                    {
                        var w = BeginJson();
                        w.WriteStartObject();
                        WriteOptionalReqId(w, reqId);
                        w.WriteBoolean("ok"u8, true);
                        w.WriteEndObject();
                        FlushJson(stdout);
                        return 0;
                    }
                    else
                    {
                        WriteError(stdout, reqId, $"unknown_op:{opEl.GetString()}");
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
        }
        finally
        {
            _stepCts.Dispose();
            OutputWriter.Dispose();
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

        var w = BeginJson();
        w.WriteStartObject();
        WriteOptionalReqId(w, reqId);
        w.WriteBoolean("ok"u8, true);
        w.WriteString("solver_id"u8, solverId);
        w.WriteString("solver_name"u8, solverName);
        w.WriteString("mode"u8, modeStr);
        w.WriteString("device"u8, "cpu"u8);
        w.WritePropertyName("supported_actions"u8);
        w.WriteStartArray();
        foreach (var actionName in supportedActions)
            w.WriteStringValue(actionName);
        w.WriteEndArray();
        w.WriteString("version"u8, CraftimizerVersion);
        w.WritePropertyName("capabilities"u8);
        w.WriteStartObject();
        w.WriteBoolean("mission_context"u8, false);
        w.WriteBoolean("time_budget_aware"u8, false);
        w.WriteBoolean("supports_stellar_steady_hand"u8, false);
        w.WriteString("supports_material_miracle"u8, "none"u8);
        w.WriteBoolean("macro_reads_good_bonus"u8, false);
        w.WriteBoolean("timing_sensitive"u8, true);
        w.WriteString("compute_profile"u8, "heap_managed"u8);
        w.WriteString("memory_profile"u8, "low"u8);
        w.WriteBoolean("prefers_isolated_process"u8, options.Mode == AdapterMode.Macro);
        w.WriteEndObject();
        w.WriteEndObject();
        FlushJson(stdout);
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
                AppendSanitizedActions(rawAction, actions);
        }

        var w = BeginJson();
        w.WriteStartObject();
        WriteOptionalReqId(w, reqId);
        w.WriteBoolean("ok"u8, true);
        w.WriteBoolean("supported"u8, true);
        w.WritePropertyName("actions"u8);
        w.WriteStartArray();
        foreach (var act in actions)
            w.WriteStringValue(act);
        w.WriteEndArray();
        w.WriteNumber("solve_wall_ms"u8, Math.Round(sw.Elapsed.TotalMilliseconds, 3));
        w.WriteNumber("iterations"u8, totalIterations);
        if (timedOut)
        {
            w.WriteBoolean("timed_out"u8, true);
            w.WriteBoolean("truncated"u8, true);
            w.WriteString("reason"u8, "timeout"u8);
        }
        else if (actions.Count == 0)
        {
            w.WriteString("reason"u8, "no_solution"u8);
        }
        w.WriteEndObject();
        FlushJson(stdout);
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
        var iterationsCfg = options.Iterations ?? DefaultStepIterations;
        var baseBudgetMs = (!options.HasCliBudgetMs && options.HasCliIterations) ? 0 : options.BudgetMs;
        var effectiveThreads = Math.Max(1, options.Threads);
        var baseMaxSteps = options.HasCliMaxSteps
            ? Math.Max(1, options.MaxSteps)
            : Math.Max(options.MaxSteps, caseMaxSteps);
        var baseConfigTemplate = new SolverConfig
        {
            Algorithm = SolverAlgorithm.NextActionForked,
            Iterations = iterationsCfg,
            MaxIterations = Math.Max(iterationsCfg, 1_500_000),
            MaxTimeMs = baseBudgetMs,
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

        var w = BeginJson();
        w.WriteStartObject();
        WriteOptionalReqId(w, reqId);
        w.WriteBoolean("ok"u8, true);
        w.WriteBoolean("supported"u8, true);
        w.WriteNumber("prepare_wall_ms"u8, Math.Round(sw.Elapsed.TotalMilliseconds, 3));
        w.WriteEndObject();
        FlushJson(stdout);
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

        var effectiveIterations = options.Iterations ?? DefaultStepIterations;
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

        if (!_stepCts.TryReset())
        {
            _stepCts.Dispose();
            _stepCts = new CancellationTokenSource();
        }
        var cts = _stepCts;

        var sw = Stopwatch.StartNew();
        cts.CancelAfter(safetyTimeoutMs);
        try
        {
            using var solver = new SolverClass(config, simState) { Token = cts.Token };
            solver.Start();
            var sol = solver.GetSafeTask().GetAwaiter().GetResult();
            totalIterations = ReadSolverRawProgress(solver);

            if (sol is { Actions: { Count: > 0 } rawActions })
            {
                chosenAction = ToProtocolActionName(FirstSanitizedAction(rawActions[0]));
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
        finally
        {
            cts.CancelAfter(Timeout.Infinite);
        }
        sw.Stop();

        var solveWallUs = (long)Math.Round(sw.Elapsed.TotalMicroseconds);

        var w = BeginJson();
        w.WriteStartObject();
        WriteOptionalReqId(w, reqId);
        w.WriteBoolean("ok"u8, true);
        if (chosenAction is not null)
            w.WriteString("action"u8, chosenAction);
        else
            w.WriteNull("action"u8);
        w.WriteNumber("solve_wall_us"u8, solveWallUs);
        w.WriteNumber("iterations"u8, totalIterations);
        if (timedOut)
        {
            w.WriteBoolean("timed_out"u8, true);
            w.WriteBoolean("truncated"u8, true);
            w.WriteString("reason"u8, "timeout"u8);
        }
        else if (chosenAction is null)
        {
            w.WriteString("reason"u8, "no_action"u8);
        }
        w.WriteEndObject();
        FlushJson(stdout);
    }

    private static void HandleEpisodeEnd(
        Stream stdout,
        JsonElement root,
        JsonElement? reqId,
        Dictionary<string, EpisodeContext> episodes)
    {
        if (root.TryGetProperty("episode_id"u8, out var epIdEl) && epIdEl.ValueKind == JsonValueKind.String)
            episodes.Remove(epIdEl.GetString()!);

        var w = BeginJson();
        w.WriteStartObject();
        WriteOptionalReqId(w, reqId);
        w.WriteBoolean("ok"u8, true);
        w.WriteEndObject();
        FlushJson(stdout);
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
            Durability = GetIntOrDefault(stateEl, "durability"u8, input.Recipe.MaxDurability),
            Progress = GetIntOrDefault(stateEl, "progress"u8, 0),
            Quality = GetIntOrDefault(stateEl, "quality"u8, input.StartingQuality),
            CP = GetIntOrDefault(stateEl, "cp"u8, input.Stats.CP),
            Condition = ParseCondition(stateEl),
        };

        if (stateEl.TryGetProperty("buffs"u8, out var buffsEl) && buffsEl.ValueKind == JsonValueKind.Object)
        {
            var wasteNotTurns = Math.Clamp(GetIntOrDefault(buffsEl, "waste_not"u8, 0), 0, 255);
            var effects = new Effects
            {
                InnerQuiet = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "inner_quiet"u8, 0), 0, 10),
                WasteNot = wasteNotTurns is > 0 and <= 4 ? (byte)wasteNotTurns : (byte)0,
                WasteNot2 = wasteNotTurns > 4 ? (byte)wasteNotTurns : (byte)0,
                Innovation = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "innovation"u8, 0), 0, 255),
                Veneration = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "veneration"u8, 0), 0, 255),
                GreatStrides = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "great_strides"u8, 0), 0, 255),
                MuscleMemory = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "muscle_memory"u8, 0), 0, 255),
                Manipulation = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "manipulation"u8, 0), 0, 255),
                FinalAppraisal = (byte)Math.Clamp(GetIntOrDefault(buffsEl, "final_appraisal"u8, 0), 0, 255),
                Expedience = (byte)(GetBoolOrDefault(buffsEl, "expedience"u8, false) ? 1 : 0),
                TrainedPerfection = GetBoolOrDefault(buffsEl, "trained_perfection_active"u8, false),
                HeartAndSoul = GetBoolOrDefault(buffsEl, "heart_and_soul_active"u8, false),
            };

            var carefulObsCharges = Math.Clamp(GetIntOrDefault(buffsEl, "careful_observation_charges"u8, 3), 0, 3);
            var actionStates = new ActionStates
            {
                Combo = ParseCombo(buffsEl),
                CarefulObservationCount = (byte)(3 - carefulObsCharges),
                UsedHeartAndSoul = !GetBoolOrDefault(buffsEl, "heart_and_soul_available"u8, true),
                UsedQuickInnovation = !GetBoolOrDefault(buffsEl, "quick_innovation_available"u8, true),
                UsedTrainedPerfection = !GetBoolOrDefault(buffsEl, "trained_perfection_available"u8, true),
            };

            simState.ActiveEffects = effects;
            simState.ActionStates = actionStates;
        }

        return simState;
    }

    private static Condition ParseCondition(JsonElement stateEl)
    {
        if (!stateEl.TryGetProperty("condition"u8, out var el) || el.ValueKind != JsonValueKind.String)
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
        return ParseConditionSlow(el.GetString());
    }

    private static Condition ParseConditionSlow(string? name)
    {
        if (string.IsNullOrWhiteSpace(name))
            return Condition.Normal;
        var span = name.AsSpan().Trim();
        if (span.Equals("normal", StringComparison.OrdinalIgnoreCase)) return Condition.Normal;
        if (span.Equals("good", StringComparison.OrdinalIgnoreCase)) return Condition.Good;
        if (span.Equals("excellent", StringComparison.OrdinalIgnoreCase)) return Condition.Excellent;
        if (span.Equals("poor", StringComparison.OrdinalIgnoreCase)) return Condition.Poor;
        if (span.Equals("centered", StringComparison.OrdinalIgnoreCase)) return Condition.Centered;
        if (span.Equals("sturdy", StringComparison.OrdinalIgnoreCase)) return Condition.Sturdy;
        if (span.Equals("pliant", StringComparison.OrdinalIgnoreCase)) return Condition.Pliant;
        if (span.Equals("malleable", StringComparison.OrdinalIgnoreCase)) return Condition.Malleable;
        if (span.Equals("primed", StringComparison.OrdinalIgnoreCase)) return Condition.Primed;
        if (span.Equals("goodomen", StringComparison.OrdinalIgnoreCase) || span.Equals("good_omen", StringComparison.OrdinalIgnoreCase)) return Condition.GoodOmen;
        if (span.Equals("robust", StringComparison.OrdinalIgnoreCase)) return Condition.Robust;
        return Condition.Normal;
    }

    private static ActionProc ParseCombo(JsonElement buffsEl)
    {
        if (!buffsEl.TryGetProperty("combo"u8, out var el) || el.ValueKind != JsonValueKind.String)
            return ActionProc.None;

        if (el.ValueEquals("None"u8) || el.ValueEquals(""u8)) return ActionProc.None;
        if (el.ValueEquals("BasicTouch"u8)) return ActionProc.UsedBasicTouch;
        if (el.ValueEquals("StandardTouch"u8) || el.ValueEquals("Observe"u8)) return ActionProc.AdvancedTouch;
        return ParseComboSlow(el.GetString());
    }

    private static ActionProc ParseComboSlow(string? name)
    {
        if (string.IsNullOrWhiteSpace(name))
            return ActionProc.None;
        var span = name.AsSpan().Trim();
        if (span.Equals("none", StringComparison.OrdinalIgnoreCase))
            return ActionProc.None;
        // Protocol ExpertCombo: "BasicTouch" means BasicTouch was just used (next: StandardTouch/RefinedTouch)
        if (span.Equals("basictouch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("basic_touch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("usedbasictouch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("used_basic_touch", StringComparison.OrdinalIgnoreCase))
            return ActionProc.UsedBasicTouch;
        // Protocol ExpertCombo: "StandardTouch" (or Observe) means next AdvancedTouch is combo'd
        if (span.Equals("standardtouch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("standard_touch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("advancedtouch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("advanced_touch", StringComparison.OrdinalIgnoreCase)
            || span.Equals("observe", StringComparison.OrdinalIgnoreCase)
            || span.Equals("observed", StringComparison.OrdinalIgnoreCase))
            return ActionProc.AdvancedTouch;
        return ActionProc.None;
    }

    private static ActionType FirstSanitizedAction(ActionType action)
    {
        while (action.Base() is BaseComboAction combo)
            action = combo.ActionTypeA;
        return action;
    }

    private static void AppendSanitizedActions(ActionType action, List<string> target)
    {
        if (action.Base() is BaseComboAction combo)
        {
            AppendSanitizedActions(combo.ActionTypeA, target);
            AppendSanitizedActions(combo.ActionTypeB, target);
        }
        else
        {
            target.Add(ToProtocolActionName(action));
        }
    }

    private static void AddSanitizedActions(ActionType action, HashSet<string> target)
    {
        if (action.Base() is BaseComboAction combo)
        {
            AddSanitizedActions(combo.ActionTypeA, target);
            AddSanitizedActions(combo.ActionTypeB, target);
        }
        else
        {
            target.Add(ToProtocolActionName(action));
        }
    }

    private static string ToProtocolActionName(ActionType action)
    {
        var idx = (int)action;
        if ((uint)idx < (uint)ProtocolActionNames.Length)
            return ProtocolActionNames[idx];
        return action.ToString();
    }

    private static string[] GetSupportedProtocolActions(AdapterMode mode)
    {
        var pool = mode == AdapterMode.Macro
            ? SolverConfig.DeterministicActionPool
            : SolverConfig.RandomizedActionPool;

        var set = new HashSet<string>(StringComparer.Ordinal);
        foreach (var act in pool)
            AddSanitizedActions(act, set);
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
        if (SolverProgressGetter is not null)
            return Math.Max(0, SolverProgressGetter(solver));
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

    private static void WriteError(Stream stdout, JsonElement? reqId, string error)
    {
        var w = BeginJson();
        w.WriteStartObject();
        WriteOptionalReqId(w, reqId);
        w.WriteBoolean("ok"u8, false);
        w.WriteString("error"u8, error);
        w.WriteEndObject();
        FlushJson(stdout);
    }

    private static void WriteOptionalReqId(Utf8JsonWriter w, JsonElement? reqId)
    {
        if (reqId is { } id)
        {
            w.WritePropertyName("req_id"u8);
            id.WriteTo(w);
        }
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

    private static bool TryGetInt(JsonElement obj, ReadOnlySpan<byte> prop, out int value)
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

    private static int GetIntOrDefault(JsonElement obj, ReadOnlySpan<byte> prop, int fallback) =>
        TryGetInt(obj, prop, out var v) ? v : fallback;

    private static bool TryGetBool(JsonElement obj, ReadOnlySpan<byte> prop, out bool value)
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

    private static bool GetBoolOrDefault(JsonElement obj, ReadOnlySpan<byte> prop, bool fallback) =>
        TryGetBool(obj, prop, out var v) ? v : fallback;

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
}
