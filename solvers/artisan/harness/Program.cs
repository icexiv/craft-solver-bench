using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using Artisan;
using Artisan.CraftingLogic;
using Artisan.CraftingLogic.CraftData;
using Artisan.CraftingLogic.Solvers;
using Artisan.RawInformation.Character;

namespace ArtisanHeadless;

internal sealed record RunMetrics(
    string Scenario,
    string SolverName,
    int Seeds,
    int Completed,
    int TargetMet,
    double MeanQuality,
    double MeanSteps,
    double MeanCraftMs,
    double MeanStepMs,
    double P50StepMs,
    double P95StepMs,
    double MaxStepMs,
    double FirstCraftMs,
    string SampleTrace);

internal static class Program
{
    private const int MaxSteps = 120;

    public static int Main(string[] args)
    {
        CultureInfo.DefaultThreadCurrentCulture = CultureInfo.InvariantCulture;
        StandardSolverLookahead.ActionName = static a => a.ToString();

        int seeds = ParseIntArg(args, "--seeds", 10);
        bool verboseTrace = args.Contains("--trace");
        string? only = ParseStringArg(args, "--only");

        Console.WriteLine("=== Artisan Headless Solver Smoke & Benchmark ===");
        Console.WriteLine($"Runtime: .NET {Environment.Version} | OS: {Environment.OSVersion} | CPUs: {Environment.ProcessorCount}");
        Console.WriteLine($"Lookahead Defaults: StandardBeam={StandardSolverPlanner.BeamWidth}, Replan={StandardSolverPlanner.ReplanWidth}, OpenerSamples={StandardSolverLookahead.OpenerSamples}, ExpertSamples={ExpertSolverLookahead.Samples}, ExpertFinalists={ExpertSolverLookahead.Finalists}, ExpertConfidence={ExpertSolverLookahead.Confidence}");
        Console.WriteLine($"SolverThreads.Background threads: {Math.Clamp(Environment.ProcessorCount / 4, 2, 4)} (Parallel MaxDegreeOfParallelism: {Math.Clamp(Environment.ProcessorCount / 4, 1, 4)})");
        Console.WriteLine();

        // 1) Standard 7.x Lv100 3-star HQ recipe (7500 Prog, 16500 Qual, 70 Dura; 170/150 div, 90/75 mod)
        var stdCraft = new CraftState
        {
            StatCraftsmanship = 5380,
            StatControl = 5100,
            StatCP = 640,
            StatLevel = 100,
            UnlockedManipulation = true,
            Specialist = true,
            SplendorCosmic = false,
            CraftHQ = true,
            CraftCollectible = false,
            CraftExpert = false,
            CraftLevel = 100,
            CraftDurability = 70,
            CraftProgress = 7500,
            CraftProgressDivider = 170,
            CraftProgressModifier = 90,
            CraftQualityDivider = 150,
            CraftQualityModifier = 75,
            CraftQualityMax = 16500,
            CraftQualityMin1 = 0,
            CraftQualityMin2 = 0,
            CraftQualityMin3 = 16500,
            CraftRequiredQuality = 0,
            ConditionFlags = ConditionFlags.Normal | ConditionFlags.Good | ConditionFlags.Excellent | ConditionFlags.Poor,
            CraftConditionProbabilities = CraftState.NormalCraftConditionProbabilities(100),
            InitialQuality = 0,
        };

        // 2) Tight 7.x Expert recipe (rlvl 11250 Prog, 31520 Qual, 80 Dura, 180/180 div, 100/100 mod; flags=1523: N/G/C/S/Pl/M/Pr/R)
        var expert7xTightPliant = new CraftState
        {
            StatCraftsmanship = 5400,
            StatControl = 5150,
            StatCP = 640,
            StatLevel = 100,
            UnlockedManipulation = true,
            Specialist = true,
            SplendorCosmic = true,
            CraftHQ = false,
            CraftCollectible = true,
            CraftExpert = true,
            IshgardExpert = false,
            IsCosmic = false,
            CraftLevel = 100,
            CraftDurability = 80,
            CraftProgress = 11250,
            CraftProgressDivider = 180,
            CraftProgressModifier = 100,
            CraftQualityDivider = 180,
            CraftQualityModifier = 100,
            CraftQualityMax = 31520,
            CraftQualityMin1 = 18000,
            CraftQualityMin2 = 24000,
            CraftQualityMin3 = 31520,
            CraftRequiredQuality = 0,
            ConditionFlags = (ConditionFlags)1523,
            CraftConditionProbabilities = CraftState.ExpertConditionOdds[1523],
            InitialQuality = 0,
        };

        // 3) Tight 7.x Expert WITHOUT Pliant (flags=1459: N/G/C/S/M/Pr/R) — tests no-Pliant durability cliff
        var expert7xNoPliant = expert7xTightPliant with
        {
            ConditionFlags = (ConditionFlags)1459,
            CraftConditionProbabilities = CraftState.ExpertConditionOdds[1459],
        };

        // 4) Cosmic Exploration Expert with Duty Actions (Material Miracle + Stellar Steady Hand, flags=1491)
        var cosmicExpertCraft = new CraftState
        {
            StatCraftsmanship = 5400,
            StatControl = 5150,
            StatCP = 640,
            StatLevel = 100,
            UnlockedManipulation = true,
            Specialist = true,
            SplendorCosmic = true,
            CraftHQ = false,
            CraftCollectible = true,
            CraftExpert = true,
            IshgardExpert = false,
            IsCosmic = true,
            CraftLevel = 100,
            CraftDurability = 60,
            CraftProgress = 9000,
            CraftProgressDivider = 170,
            CraftProgressModifier = 90,
            CraftQualityDivider = 150,
            CraftQualityModifier = 75,
            CraftQualityMax = 20000,
            CraftQualityMin1 = 10000,
            CraftQualityMin2 = 15000,
            CraftQualityMin3 = 20000,
            CraftRequiredQuality = 0,
            ConditionFlags = (ConditionFlags)1491,
            CraftConditionProbabilities = CraftState.ExpertConditionOdds[1491],
            MissionHasMaterialMiracle = true,
            MissionHasSteadyHand = true,
            CurrentSteadyHandCharges = 2,
            InitialQuality = 0,
        };

        var results = new List<RunMetrics>();
        bool ShouldRun(string tag) => string.IsNullOrEmpty(only) || only.Equals(tag, StringComparison.OrdinalIgnoreCase);

        if (ShouldRun("standard"))
        {
            ConfigureStandard(lookahead: false, opener: StandardOpener.MuscleMemory);
            results.Add(RunScenario("Standard_7x_NormalOnly", "StandardSolver(rules)", stdCraft, 1, normalOnly: true, () => new StandardSolver()));
            results.Add(RunScenario("Standard_7x_RandomCond", "StandardSolver(rules)", stdCraft, seeds, normalOnly: false, () => new StandardSolver()));

            ConfigureStandard(lookahead: true, opener: StandardOpener.MuscleMemory);
            results.Add(RunScenario("Standard_7x_NormalOnly", "StandardSolver(lookahead+beam1024)", stdCraft, 1, normalOnly: true, () => new StandardSolver()));
            results.Add(RunScenario("Standard_7x_RandomCond", "StandardSolver(lookahead+beam1024)", stdCraft, seeds, normalOnly: false, () => new StandardSolver()));

            ConfigureStandard(lookahead: true, opener: StandardOpener.Dynamic);
            results.Add(RunScenario("Standard_7x_RandomCond", "StandardSolver(dynamic+lookahead)", stdCraft, Math.Min(seeds, 5), normalOnly: false, () => new StandardSolver()));
        }

        if (ShouldRun("expert"))
        {
            ConfigureExpert(lookahead: false);
            results.Add(RunScenario("Expert_7x_Pliant1523", "ExpertSolver(rules)", expert7xTightPliant, seeds, normalOnly: false, () => CreateExpertSolver(useMM: 0, useSteady: 0)));

            ConfigureExpert(lookahead: true);
            results.Add(RunScenario("Expert_7x_Pliant1523", "ExpertSolver(lookahead32)", expert7xTightPliant, seeds, normalOnly: false, () => CreateExpertSolver(useMM: 0, useSteady: 0)));

            ConfigureExpert(lookahead: false);
            results.Add(RunScenario("Expert_7x_NoPliant1459", "ExpertSolver(rules)", expert7xNoPliant, seeds, normalOnly: false, () => CreateExpertSolver(useMM: 0, useSteady: 0)));

            ConfigureExpert(lookahead: true);
            results.Add(RunScenario("Expert_7x_NoPliant1459", "ExpertSolver(lookahead32)", expert7xNoPliant, seeds, normalOnly: false, () => CreateExpertSolver(useMM: 0, useSteady: 0)));
        }

        if (ShouldRun("cosmic"))
        {
            ConfigureExpert(lookahead: true);
            results.Add(RunScenario("Cosmic_Expert_MM+SH", "ExpertSolver(lookahead32,MM+SH)", cosmicExpertCraft, Math.Min(seeds, 5), normalOnly: false, () => CreateExpertSolver(useMM: 1, useSteady: 2)));
        }

        Console.WriteLine();
        Console.WriteLine("=== Summary Table ===");
        Console.WriteLine($"{"Scenario",-24} | {"Solver",-35} | {"Seeds",5} | {"Fin%",6} | {"Goal%",6} | {"AvgQual",8} | {"Steps",5} | {"1st(ms)",8} | {"Craft(ms)",9} | {"Step(ms)",8} | {"P50(ms)",8} | {"P95(ms)",8} | {"Max(ms)",8}");
        Console.WriteLine(new string('-', 166));
        foreach (var r in results)
        {
            double finPct = 100.0 * r.Completed / r.Seeds;
            double goalPct = 100.0 * r.TargetMet / r.Seeds;
            Console.WriteLine($"{r.Scenario,-24} | {r.SolverName,-35} | {r.Seeds,5} | {finPct,5:F1}% | {goalPct,5:F1}% | {r.MeanQuality,8:F0} | {r.MeanSteps,5:F1} | {r.FirstCraftMs,8:F2} | {r.MeanCraftMs,9:F2} | {r.MeanStepMs,8:F3} | {r.P50StepMs,8:F3} | {r.P95StepMs,8:F3} | {r.MaxStepMs,8:F2}");
        }

        if (verboseTrace)
        {
            Console.WriteLine();
            Console.WriteLine("=== Sample Traces (Seed 0) ===");
            foreach (var r in results)
            {
                Console.WriteLine($"[{r.Scenario} | {r.SolverName}]");
                Console.WriteLine($"  {r.SampleTrace}");
            }
        }

        PrintProcessResourceStats();
        SolverThreads.Stop();

        bool ok = results.Count > 0 && results.All(r => r.Completed > 0);
        return ok ? 0 : 1;
    }

    private static void ConfigureStandard(bool lookahead, StandardOpener opener)
    {
        P.Config.StandardSolverLookahead = lookahead;
        P.Config.StandardOpener = opener;
        P.Config.MaxPercentage = 100;
        P.Config.MaxIQPrepTouch = 10;
        P.Config.UseSpecialist = false;
    }

    private static void ConfigureExpert(bool lookahead)
    {
        P.Config.ExpertSolverLookahead = lookahead;
    }

    private static ExpertSolver CreateExpertSolver(int useMM, int useSteady)
    {
        var solver = new ExpertSolver();
        var profile = new ExpertSolverProfiles.ExpertProfile
        {
            ID = 1,
            Name = "HeadlessDefault",
            Settings = new ExpertSolverSettings
            {
                MaxMaterialMiracleUses = useMM,
                MaxSteadyUses = useSteady,
                UseMMWhen = ExpertSolverSettings.MMSet.AfterOpener,
            },
        };
        solver.SetActiveProfile(profile);
        return solver;
    }

    private static RunMetrics RunScenario(string scenario, string solverName, CraftState craft, int seeds, bool normalOnly, Func<Solver> factory)
    {
        int completed = 0;
        int targetMet = 0;
        long totalQuality = 0;
        int totalSteps = 0;
        var craftLatenciesMs = new List<double>(seeds);
        var stepLatenciesMs = new List<double>(seeds * 30);
        string sampleTrace = "";

        for (int seed = 0; seed < seeds; seed++)
        {
            var rng = new Random(10000 + seed);
            var solver = factory();
            var step = Simulator.CreateInitial(craft, craft.InitialQuality);
            var actions = seed == 0 ? new List<string>() : null;

            var craftSw = Stopwatch.StartNew();
            int stepsTaken = 0;
            while (stepsTaken < MaxSteps && Simulator.Status(craft, step) == Simulator.CraftStatus.InProgress)
            {
                var stepSw = Stopwatch.StartNew();
                var rec = solver.Solve(craft, step);
                stepSw.Stop();
                stepLatenciesMs.Add(stepSw.Elapsed.TotalMilliseconds);

                if (rec.Action == Skills.None)
                {
                    actions?.Add("NONE");
                    break;
                }

                float successRoll = normalOnly ? 0f : rng.NextSingle();
                float condRoll = normalOnly ? 1f : rng.NextSingle();
                var (execRes, next) = Simulator.Execute(craft, step, rec.Action, successRoll, condRoll);
                if (execRes == Simulator.ExecuteResult.CantUse)
                {
                    actions?.Add($"CANT_USE({rec.Action})");
                    break;
                }

                actions?.Add(execRes == Simulator.ExecuteResult.Failed ? $"{rec.Action}!" : $"{rec.Action}");
                step = next;
                stepsTaken++;
            }
            craftSw.Stop();
            craftLatenciesMs.Add(craftSw.Elapsed.TotalMilliseconds);

            var status = Simulator.Status(craft, step);
            bool finished = step.Progress >= craft.CraftProgress && status != Simulator.CraftStatus.FailedDurability && status != Simulator.CraftStatus.FailedMinQuality;
            bool metGoal = status is Simulator.CraftStatus.SucceededMaxQuality or Simulator.CraftStatus.SucceededQ3 or Simulator.CraftStatus.SucceededMetQualityReq;

            if (finished) completed++;
            if (metGoal) targetMet++;
            totalQuality += Math.Min(step.Quality, craft.CraftQualityMax);
            totalSteps += stepsTaken;

            if (seed == 0 && actions != null)
            {
                sampleTrace = $"status={status}, P={step.Progress}/{craft.CraftProgress}, Q={step.Quality}/{craft.CraftQualityMax}, D={step.Durability}/{craft.CraftDurability}, CP={step.RemainingCP}/{craft.StatCP}, steps={stepsTaken} | {string.Join(" -> ", actions)}";
            }
        }

        stepLatenciesMs.Sort();
        double p50 = stepLatenciesMs.Count == 0 ? 0 : stepLatenciesMs[(int)Math.Floor(0.50 * (stepLatenciesMs.Count - 1))];
        double p95 = stepLatenciesMs.Count == 0 ? 0 : stepLatenciesMs[(int)Math.Floor(0.95 * (stepLatenciesMs.Count - 1))];
        double maxStep = stepLatenciesMs.Count == 0 ? 0 : stepLatenciesMs[^1];
        double meanStep = stepLatenciesMs.Count == 0 ? 0 : stepLatenciesMs.Average();

        Console.WriteLine($"[DONE] {scenario,-24} | {solverName,-35} | fin={completed}/{seeds} goal={targetMet}/{seeds} avgQ={totalQuality / (double)seeds:F0} avgSteps={totalSteps / (double)seeds:F1} 1st={craftLatenciesMs[0]:F2}ms avgCraft={craftLatenciesMs.Average():F2}ms avgStep={meanStep:F3}ms");

        return new RunMetrics(
            scenario,
            solverName,
            seeds,
            completed,
            targetMet,
            totalQuality / (double)seeds,
            totalSteps / (double)seeds,
            craftLatenciesMs.Average(),
            meanStep,
            p50,
            p95,
            maxStep,
            craftLatenciesMs[0],
            sampleTrace);
    }

    private static void PrintProcessResourceStats()
    {
        using var proc = Process.GetCurrentProcess();
        long vmHwmKb = 0, vmRssKb = 0, threads = 0;
        if (File.Exists("/proc/self/status"))
        {
            foreach (var line in File.ReadLines("/proc/self/status"))
            {
                var parts = line.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries);
                if (parts.Length < 2) continue;
                if (parts[0] == "VmHWM:")
                    long.TryParse(parts[1], out vmHwmKb);
                else if (parts[0] == "VmRSS:")
                    long.TryParse(parts[1], out vmRssKb);
                else if (parts[0] == "Threads:")
                    long.TryParse(parts[1], out threads);
            }
        }
        Console.WriteLine();
        Console.WriteLine("=== Process Resource Usage ===");
        Console.WriteLine($"Peak RSS (VmHWM): {vmHwmKb / 1024.0:F2} MiB ({vmHwmKb} KiB) | Current RSS (VmRSS): {vmRssKb / 1024.0:F2} MiB | Managed Heap: {GC.GetTotalMemory(false) / (1024.0 * 1024.0):F2} MiB");
        Console.WriteLine($"Threads (OS / Process): {threads} / {proc.Threads.Count} | User CPU: {proc.UserProcessorTime.TotalMilliseconds:F1} ms | Sys CPU: {proc.PrivilegedProcessorTime.TotalMilliseconds:F1} ms | Total CPU: {proc.TotalProcessorTime.TotalMilliseconds:F1} ms");
    }

    private static int ParseIntArg(string[] args, string flag, int fallback)
    {
        for (int i = 0; i < args.Length - 1; i++)
        {
            if (args[i] == flag && int.TryParse(args[i + 1], out int v))
                return Math.Max(1, v);
        }
        return fallback;
    }

    private static string? ParseStringArg(string[] args, string flag)
    {
        for (int i = 0; i < args.Length - 1; i++)
        {
            if (args[i] == flag)
                return args[i + 1];
        }
        return null;
    }
}
