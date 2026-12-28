using System.Diagnostics;
using Craftimizer.Simulator;
using Craftimizer.Simulator.Actions;
using Craftimizer.Solver;

namespace CraftimizerHarness;

internal static class Program
{
    private static int Main(string[] args)
    {
        var mode = args.Length > 0 ? args[0] : "all";
        var seed = args.Length > 1 && int.TryParse(args[1], out var s) ? s : 42;
        var threads = args.Length > 2 && int.TryParse(args[2], out var t) ? t : Math.Min(8, Environment.ProcessorCount);

        return mode switch
        {
            "stepwise-genetic" => RunStepwiseGenetic(seed, threads),
            "next-action-forked" => RunNextActionForked(seed, threads),
            "next-action-expert" => RunNextActionExpert(seed, threads),
            "raphael" => RunRaphael(seed, threads),
            "verify-quirks" => VerifyQuirks(),
            "all" => RunAll(seed, threads),
            _ => PrintUsage(mode)
        };
    }

    private static int PrintUsage(string badMode)
    {
        Console.Error.WriteLine($"Unknown mode: {badMode}");
        Console.Error.WriteLine("Usage: CraftimizerHarness <stepwise-genetic|next-action-forked|next-action-expert|raphael|verify-quirks|all> [seed] [threads]");
        return 2;
    }

    private static int RunAll(int seed, int threads)
    {
        var rc = 0;
        rc |= RunStepwiseGenetic(seed, threads);
        rc |= RunNextActionForked(seed, threads);
        rc |= RunNextActionExpert(seed, threads);
        rc |= RunRaphael(seed, threads);
        rc |= VerifyQuirks();
        return rc;
    }

    // Standard lv100 recipe from Craftimizer.Benchmark (Boonewa Soda)
    private static SimulationInput MakeNormalLv100Input(int seed) =>
        new(
            new CharacterStats
            {
                Craftsmanship = 5852,
                Control = 5103,
                CP = 664,
                Level = 100,
                CanUseManipulation = true,
                HasSplendorousBuff = false,
                IsSpecialist = false,
            },
            new RecipeInfo
            {
                IsExpert = false,
                ClassJobLevel = 100,
                ConditionsFlag = 0b1111,
                MaxDurability = 80,
                MaxQuality = 7200,
                MaxProgress = 4950,
                QualityModifier = 75,
                QualityDivider = 150,
                ProgressModifier = 90,
                ProgressDivider = 170,
            },
            startingQuality: 0,
            seed: seed
        );

    // 7.55 lv100 5-star Expert recipe: Damaged Waterway Component (rLvl=776, ConditionsFlag=1523)
    private static SimulationInput MakeWaterwayExpertInput(int seed) =>
        new(
            new CharacterStats
            {
                Craftsmanship = 5900,
                Control = 5600,
                CP = 740,
                Level = 100,
                CanUseManipulation = true,
                HasSplendorousBuff = false,
                IsSpecialist = true,
            },
            new RecipeInfo
            {
                IsExpert = true,
                ClassJobLevel = 100,
                ConditionsFlag = 1523, // Normal|Good|Centered|Sturdy|Pliant|Malleable|Primed|Robust
                MaxDurability = 60,
                MaxQuality = 31520,
                MaxProgress = 11250,
                CollectableTargetQuality = 31500,
                QualityModifier = 100,
                QualityDivider = 180,
                ProgressModifier = 100,
                ProgressDivider = 180,
            },
            startingQuality: 0,
            seed: seed
        );

    private static int RunStepwiseGenetic(int seed, int threads)
    {
        Console.WriteLine($"=== Mode: StepwiseGenetic (seed={seed}, threads={threads}) ===");
        var input = MakeNormalLv100Input(seed);
        var initialState = new SimulationState(input);
        var config = new SolverConfig
        {
            Algorithm = SolverAlgorithm.StepwiseGenetic,
            Iterations = 100_000,
            MaxIterations = 1_500_000,
            MaxStepCount = 30,
            ForkCount = 32,
            FurcatedActionCount = 16,
            MaxThreadCount = threads,
            ActionPool = SolverConfig.DeterministicActionPool,
        };

        var sw = Stopwatch.StartNew();
        using var solver = new Solver(config, initialState);
        solver.Start();
        var solution = solver.GetTask().GetAwaiter().GetResult();
        sw.Stop();

        var verifySim = new SimulatorNoRandom();
        var (resp, verifiedState, failedIdx) = verifySim.ExecuteMultiple(initialState, solution.Actions);

        var completed = verifiedState.Progress >= input.Recipe.MaxProgress;
        Console.WriteLine($"ElapsedMs: {sw.Elapsed.TotalMilliseconds:F2}");
        Console.WriteLine($"Completed: {completed} (VerifyResponse={resp}, FailedIdx={failedIdx})");
        Console.WriteLine($"Progress: {verifiedState.Progress}/{input.Recipe.MaxProgress}");
        Console.WriteLine($"Quality: {verifiedState.Quality}/{input.Recipe.MaxQuality} (HQ={verifiedState.HQPercent}%)");
        Console.WriteLine($"Durability: {verifiedState.Durability}/{input.Recipe.MaxDurability}, CP: {verifiedState.CP}/{input.Stats.CP}");
        Console.WriteLine($"Steps: {solution.Actions.Count}");
        Console.WriteLine($"Actions: {string.Join(", ", solution.Actions)}");
        return completed && failedIdx == -1 ? 0 : 1;
    }

    private static int RunNextActionForked(int seed, int threads)
    {
        Console.WriteLine($"=== Mode: NextActionForked single-step + closed-loop (seed={seed}, threads={threads}) ===");
        var input = MakeNormalLv100Input(seed);
        var state = new SimulationState(input);
        var envSim = new SimulatorNoRandom();
        var actionsTaken = new List<ActionType>();
        var stepTimesMs = new List<double>();
        var maxTimeMs = 200;

        var totalSw = Stopwatch.StartNew();
        while (state.Progress < input.Recipe.MaxProgress && state.Durability > 0 && state.ActionCount < 30)
        {
            var config = new SolverConfig
            {
                Algorithm = SolverAlgorithm.NextActionForked,
                Iterations = 1_000_000,
                MaxTimeMs = maxTimeMs,
                MaxStepCount = 30,
                MaxThreadCount = threads,
                ActionPool = SolverConfig.RandomizedActionPool,
            };
            var stepSw = Stopwatch.StartNew();
            using var solver = new Solver(config, state);
            solver.Start();
            var sol = solver.GetTask().GetAwaiter().GetResult();
            stepSw.Stop();
            stepTimesMs.Add(stepSw.Elapsed.TotalMilliseconds);

            if (sol.Actions.Count == 0)
                break;

            var chosen = sol.Actions[0];
            var (resp, nextState) = envSim.Execute(state, chosen);
            if (resp != ActionResponse.UsedAction)
            {
                Console.WriteLine($"Step {actionsTaken.Count + 1} failed: {chosen} -> {resp}");
                return 1;
            }
            actionsTaken.Add(chosen);
            state = nextState;
        }
        totalSw.Stop();

        var completed = state.Progress >= input.Recipe.MaxProgress;
        Console.WriteLine($"TotalElapsedMs: {totalSw.Elapsed.TotalMilliseconds:F2} (budget={maxTimeMs}ms/step, avg={stepTimesMs.Average():F2}ms, max={stepTimesMs.Max():F2}ms)");
        Console.WriteLine($"Completed: {completed}");
        Console.WriteLine($"Progress: {state.Progress}/{input.Recipe.MaxProgress}");
        Console.WriteLine($"Quality: {state.Quality}/{input.Recipe.MaxQuality} (HQ={state.HQPercent}%)");
        Console.WriteLine($"Durability: {state.Durability}/{input.Recipe.MaxDurability}, CP: {state.CP}/{input.Stats.CP}");
        Console.WriteLine($"Steps: {actionsTaken.Count}");
        Console.WriteLine($"Actions: {string.Join(", ", actionsTaken)}");
        return completed ? 0 : 1;
    }

    private static int RunNextActionExpert(int seed, int threads)
    {
        Console.WriteLine($"=== Mode: NextActionForked on 7.55 Expert Waterway rLvl=776 (seed={seed}, threads={threads}) ===");
        var input = MakeWaterwayExpertInput(seed);
        var state = new SimulationState(input);
        var envSim = new Simulator(); // Real stochastic simulator with ConditionsFlag=1523
        var actionsTaken = new List<string>();
        var stepTimesMs = new List<double>();
        var maxTimeMs = 250;

        var totalSw = Stopwatch.StartNew();
        while (state.Progress < input.Recipe.MaxProgress && state.Durability > 0 && state.ActionCount < 45)
        {
            var config = new SolverConfig
            {
                Algorithm = SolverAlgorithm.NextActionForked,
                Iterations = 1_000_000,
                MaxTimeMs = maxTimeMs,
                MaxStepCount = 45,
                MaxThreadCount = threads,
                ActionPool = SolverConfig.RandomizedActionPool,
            };
            var stepSw = Stopwatch.StartNew();
            using var solver = new Solver(config, state);
            solver.Start();
            var sol = solver.GetTask().GetAwaiter().GetResult();
            stepSw.Stop();
            stepTimesMs.Add(stepSw.Elapsed.TotalMilliseconds);

            if (sol.Actions.Count == 0)
                break;

            var condBefore = state.Condition;
            var chosen = sol.Actions[0];
            var (resp, nextState) = envSim.Execute(state, chosen);
            if (resp != ActionResponse.UsedAction)
            {
                Console.WriteLine($"Step {actionsTaken.Count + 1} failed on {condBefore}: {chosen} -> {resp}");
                break;
            }
            actionsTaken.Add($"{chosen}({condBefore})");
            state = nextState;
        }
        totalSw.Stop();

        var completed = state.Progress >= input.Recipe.MaxProgress;
        Console.WriteLine($"TotalElapsedMs: {totalSw.Elapsed.TotalMilliseconds:F2} (budget={maxTimeMs}ms/step, avg={stepTimesMs.Average():F2}ms, max={stepTimesMs.Max():F2}ms)");
        Console.WriteLine($"Completed: {completed}");
        Console.WriteLine($"Progress: {state.Progress}/{input.Recipe.MaxProgress}");
        Console.WriteLine($"Quality: {state.Quality}/{input.Recipe.MaxQuality} (Target={input.Recipe.CollectableTargetQuality})");
        Console.WriteLine($"Durability: {state.Durability}/{input.Recipe.MaxDurability}, CP: {state.CP}/{input.Stats.CP}");
        Console.WriteLine($"Steps: {actionsTaken.Count}");
        Console.WriteLine($"Trace: {string.Join(" -> ", actionsTaken)}");
        return 0;
    }

    private static int RunRaphael(int seed, int threads)
    {
        Console.WriteLine($"=== Mode: Raphael (native libraphael_bindings.so, threads={threads}) ===");
        var input = MakeNormalLv100Input(seed);
        var initialState = new SimulationState(input);
        var config = new SolverConfig
        {
            Algorithm = SolverAlgorithm.Raphael,
            Adversarial = false,
            BackloadProgress = false,
            MaxThreadCount = threads,
            ActionPool = SolverConfig.DeterministicActionPool,
        };

        var sw = Stopwatch.StartNew();
        using var solver = new Solver(config, initialState);
        solver.Start();
        var solution = solver.GetTask().GetAwaiter().GetResult();
        sw.Stop();

        var verifySim = new SimulatorNoRandom();
        var (resp, verifiedState, failedIdx) = verifySim.ExecuteMultiple(initialState, solution.Actions);
        var completed = verifiedState.Progress >= input.Recipe.MaxProgress;
        Console.WriteLine($"ElapsedMs: {sw.Elapsed.TotalMilliseconds:F2}");
        Console.WriteLine($"Completed: {completed} (VerifyResponse={resp}, FailedIdx={failedIdx})");
        Console.WriteLine($"Progress: {verifiedState.Progress}/{input.Recipe.MaxProgress}");
        Console.WriteLine($"Quality: {verifiedState.Quality}/{input.Recipe.MaxQuality} (HQ={verifiedState.HQPercent}%)");
        Console.WriteLine($"Durability: {verifiedState.Durability}/{input.Recipe.MaxDurability}, CP: {verifiedState.CP}/{input.Stats.CP}");
        Console.WriteLine($"Steps: {solution.Actions.Count}");
        Console.WriteLine($"Actions: {string.Join(", ", solution.Actions)}");
        return completed && failedIdx == -1 ? 0 : 1;
    }

    private static int VerifyQuirks()
    {
        Console.WriteLine("=== Verifying Simulator/Solver Quirks ===");

        // 1. Pliant CP check bug in BaseAction.CouldUse
        var expertInput = MakeWaterwayExpertInput(1);
        var pliantState = new SimulationState(expertInput)
        {
            StepCount = 5,
            ActionCount = 5,
            Durability = 10,
            CP = 60, // ImmaculateMend costs 112 base, 56 under Pliant!
            Condition = Condition.Pliant,
        };
        var sim = new Simulator();
        var (respPliant, _) = sim.Execute(pliantState, ActionType.ImmaculateMend);
        var actualPliantCost = new Simulator { State = pliantState }.CalculateCPCost(ActionType.ImmaculateMend.Base().DefaultCPCost);
        Console.WriteLine($"[Quirk 1 - Pliant CP CouldUse] CP=60, Pliant ImmaculateMend cost={actualPliantCost}, ExecuteResponse={respPliant} (expected UsedAction in-game, bug if CannotUseAction)");

        // 2. Risky actions (RapidSynthesis/HastyTouch) under Centered in SimulatorNoRandom
        var centeredState = new SimulationState(expertInput)
        {
            StepCount = 1,
            ActionCount = 1,
            Condition = Condition.Centered,
        };
        var noRandSim = new SimulatorNoRandom();
        var (respRapid, afterRapid) = noRandSim.Execute(centeredState, ActionType.RapidSynthesis);
        var (respHasty, afterHasty) = noRandSim.Execute(centeredState, ActionType.HastyTouch);
        Console.WriteLine($"[Quirk 2 - Risky Actions under Centered in SimulatorNoRandom] RapidSynthesis: resp={respRapid}, progress={afterRapid.Progress} (0=forced fail); HastyTouch: resp={respHasty}, quality={afterHasty.Quality} (0=forced fail)");

        // 3. Robust condition transition check
        var robustState = new SimulationState(expertInput)
        {
            StepCount = 1,
            ActionCount = 1,
            Condition = Condition.Robust,
        };
        var (_, afterRobust) = noRandSim.Execute(robustState, ActionType.BasicTouch);
        var (_, afterSturdy) = noRandSim.Execute(afterRobust, ActionType.BasicTouch);
        Console.WriteLine($"[Quirk 3 - Robust deterministic lookahead] Robust -> {afterRobust.Condition} (durCost={robustState.Durability - afterRobust.Durability}) -> {afterSturdy.Condition} (durCost={afterRobust.Durability - afterSturdy.Durability})");

        // 4. Low-durability (D=35) ImmaculateMend heuristic check
        var d35Input = new SimulationInput(
            expertInput.Stats,
            expertInput.Recipe with { MaxDurability = 35, MaxProgress = 5622, MaxQuality = 14204, IsExpert = false },
            0, 1);
        var lowDurState = new SimulationState(d35Input)
        {
            StepCount = 3,
            ActionCount = 3,
            Durability = 5,
            CP = 500,
        };
        var strictCfg = new SolverConfig
        {
            Algorithm = SolverAlgorithm.NextActionForked,
            Iterations = 5000,
            MaxTimeMs = 100,
            MaxThreadCount = 2,
            StrictActions = true,
            ActionPool = [ActionType.ImmaculateMend, ActionType.BasicSynthesis],
        };
        using var strictSolver = new Solver(strictCfg, lowDurState);
        strictSolver.Start();
        var strictSol = strictSolver.GetTask().GetAwaiter().GetResult();
        Console.WriteLine($"[Quirk 4 - D<=45 ImmaculateMend blocked by StrictActions] MaxDur=35, Dur=5, Pool=[ImmaculateMend, BasicSynthesis], StrictActions=true -> chosen={string.Join(",", strictSol.Actions)}");

        return 0;
    }
}
