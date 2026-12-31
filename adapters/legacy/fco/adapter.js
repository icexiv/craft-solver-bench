#!/usr/bin/env bun
/**
 * NDJSON v1 macro adapter for FCO (doxxx/ffxiv-craft-opt-web, Patch 5.21 / Lv80 cutoff).
 * Executes worker.js offline inside a vm sandbox using Bun (never Node),
 * without modifying upstream source.
 */

import fs from "fs";
import path from "path";
import vm from "vm";

const HERE = import.meta.dir;
const BENCH_ROOT = path.resolve(HERE, "../../..");
const FCO_BASE = path.join(BENCH_ROOT, "solvers/classic-and-legacy/fco");
const APP_DIR = fs.existsSync(path.join(FCO_BASE, "ffxiv-craft-opt-web/app"))
  ? path.join(FCO_BASE, "ffxiv-craft-opt-web/app")
  : path.join(FCO_BASE, "web/app");
const WORKER_PATH = path.join(APP_DIR, "js/solver/worker.js");

const JOB_FULL_NAME = {
  CRP: "Carpenter",
  BSM: "Blacksmith",
  ARM: "Armorer",
  GSM: "Goldsmith",
  LTW: "Leatherworker",
  WVR: "Weaver",
  ALC: "Alchemist",
  CUL: "Culinarian",
};

const ACTION_MAP = {
  observe: "Observe",
  basicSynth: "BasicSynthesis",
  basicSynth2: "BasicSynthesis",
  carefulSynthesis: "CarefulSynthesis",
  rapidSynthesis: "RapidSynthesis",
  rapidSynthesis2: "RapidSynthesis",
  flawlessSynthesis: "FlawlessSynthesis",
  basicTouch: "BasicTouch",
  standardTouch: "StandardTouch",
  hastyTouch: "HastyTouch",
  byregotsBlessing: "ByregotsBlessing",
  mastersMend: "MasterMend",
  tricksOfTheTrade: "TricksOfTheTrade",
  innerQuiet: "InnerQuiet",
  manipulation: "Manipulation",
  wasteNot: "WasteNot",
  wasteNot2: "WasteNot2",
  veneration: "Veneration",
  innovation: "Innovation",
  greatStrides: "GreatStrides",
  preciseTouch: "PreciseTouch",
  muscleMemory: "MuscleMemory",
  brandOfTheElements: "BrandOfTheElements",
  nameOfTheElements: "NameOfTheElements",
  patientTouch: "PatientTouch",
  prudentTouch: "PrudentTouch",
  focusedSynthesis: "FocusedSynthesis",
  focusedTouch: "FocusedTouch",
  reflect: "Reflect",
  preparatoryTouch: "PreparatoryTouch",
  groundwork: "Groundwork",
  delicateSynthesis: "DelicateSynthesis",
  intensiveSynthesis: "IntensiveSynthesis",
  trainedEye: "TrainedEye",
};

const REMOVED_LEGACY_ACTIONS = new Set([
  "InnerQuiet",
  "FocusedSynthesis",
  "FocusedTouch",
  "PatientTouch",
  "BrandOfTheElements",
  "NameOfTheElements",
  "FlawlessSynthesis",
]);

const SUPPORTED_ACTIONS = Array.from(
  new Set(Object.values(ACTION_MAP).filter((a) => !REMOVED_LEGACY_ACTIONS.has(a)))
);

// Ordered level-gated 5.2 deterministic macro action catalog (matching FCO's action table)
const FCO_ACTION_LEVELS = [
  ["basicSynth", 1],
  ["basicTouch", 5],
  ["mastersMend", 7],
  ["observe", 13],
  ["wasteNot", 15],
  ["veneration", 15],
  ["standardTouch", 18],
  ["greatStrides", 21],
  ["innovation", 26],
  ["basicSynth2", 31],
  ["wasteNot2", 47],
  ["byregotsBlessing", 50],
  ["muscleMemory", 54],
  ["carefulSynthesis", 62],
  ["manipulation", 65],
  ["prudentTouch", 66],
  ["focusedSynthesis", 67],
  ["focusedTouch", 68],
  ["reflect", 69],
  ["preparatoryTouch", 71],
  ["groundwork", 72],
  ["delicateSynthesis", 76],
  ["trainedEye", 80],
  ["innerQuiet", 11],
];

function parsePatch(patchStr) {
  if (!patchStr) return null;
  const m = String(patchStr).match(/^\s*(\d+)\.(\d+)/);
  if (!m) return null;
  const major = parseInt(m[1], 10);
  const minor100 = parseInt(m[2].padEnd(2, "0").slice(0, 2), 10);
  return [major, minor100];
}

function checkSupported(caseObj) {
  const recipe = caseObj?.recipe ?? {};
  const crafter = caseObj?.crafter ?? {};
  const patch = parsePatch(caseObj?.patch);
  const level = Number(crafter.level ?? 0);
  const rlvl = Number(recipe.recipe_level ?? 0);
  const isExpert = Boolean(recipe.is_expert);
  const isCosmic = Boolean(recipe.is_cosmic);

  if (isExpert || isCosmic || level > 80 || rlvl > 520) {
    return { supported: false, reason: "cutoff_patch_5.21_lv80" };
  }
  if (patch !== null && (patch[0] > 5 || (patch[0] === 5 && patch[1] > 21))) {
    return { supported: false, reason: "cutoff_patch_5.21_lv80" };
  }
  if (level <= 0 || rlvl <= 0) {
    return { supported: false, reason: "invalid_recipe_or_crafter_level" };
  }
  return { supported: true };
}

function buildActionPool(crafterLevel, recipeJobLevel, hasManipulation) {
  const actions = [];
  for (const [name, minLv] of FCO_ACTION_LEVELS) {
    if (crafterLevel < minLv) continue;
    if (name === "basicSynth" && crafterLevel >= 31) continue;
    if (name === "manipulation" && !hasManipulation) continue;
    if (name === "trainedEye" && crafterLevel - recipeJobLevel < 10) continue;
    actions.push(name);
  }
  return actions;
}

function createWorkerSandbox() {
  let finalResult = null;
  let lastError = null;

  // Redirect worker console output to stderr so stdout stays strictly NDJSON
  const sandboxConsole = {
    log: (...args) => console.error(...args),
    warn: (...args) => console.error(...args),
    error: (...args) => console.error(...args),
    info: (...args) => console.error(...args),
    debug: (...args) => console.error(...args),
    trace: (...args) => console.error(...args),
    assert: (cond, ...args) => {
      if (!cond) console.error("ASSERT:", ...args);
    },
  };

  const ctx = vm.createContext({
    console: sandboxConsole,
    setTimeout,
    clearTimeout,
  });
  ctx.self = ctx;
  ctx.window = ctx;

  ctx.importScripts = (...files) => {
    for (const rel of files) {
      const full = path.resolve(APP_DIR, "js/solver", rel);
      vm.runInContext(fs.readFileSync(full, "utf8"), ctx, { filename: full });
    }
  };

  ctx.postMessage = (msg) => {
    if (msg.progress) {
      if (msg.progress.generationsCompleted < msg.progress.maxGenerations) {
        ctx.onmessage({ data: "rungen" });
      } else {
        ctx.onmessage({ data: "finish" });
      }
    } else if (msg.success) {
      finalResult = msg.success;
    } else if (msg.error) {
      lastError = msg.error;
    }
  };

  vm.runInContext(fs.readFileSync(WORKER_PATH, "utf8"), ctx, { filename: WORKER_PATH });

  return {
    run(settings) {
      finalResult = null;
      lastError = null;
      ctx.onmessage({ data: { start: settings } });
      if (lastError) {
        throw new Error("FCO solver error: " + JSON.stringify(lastError));
      }
      if (!finalResult) {
        throw new Error("FCO solver produced no result");
      }
      return finalResult;
    },
  };
}

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

function parseCliArgs(argv) {
  let generations = 40;
  let population = 100;
  let seed = 42;
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--generations" && argv[i + 1]) {
      generations = Math.max(1, parseInt(argv[++i], 10) || 40);
    } else if (a === "--population" && argv[i + 1]) {
      population = Math.max(10, parseInt(argv[++i], 10) || 100);
    } else if (a === "--seed" && argv[i + 1]) {
      seed = parseInt(argv[++i], 10) || 42;
    }
  }
  return { generations, population, seed };
}

async function main() {
  const cli = parseCliArgs(process.argv.slice(2));
  let generations = cli.generations;
  let population = cli.population;
  let seed = cli.seed;

  const decoder = new TextDecoder();
  let buffer = "";

  for await (const chunk of Bun.stdin.stream()) {
    buffer += decoder.decode(chunk, { stream: true });
    let nlIdx;
    while ((nlIdx = buffer.indexOf("\n")) !== -1) {
      const line = buffer.slice(0, nlIdx).trim();
      buffer = buffer.slice(nlIdx + 1);
      if (!line) continue;

      let msg;
      try {
        msg = JSON.parse(line);
      } catch (err) {
        emit({ ok: false, error: `invalid_json: ${err?.message ?? err}` });
        continue;
      }

      const op = msg.op;
      const reqId = msg.req_id;

      if (op === "hello") {
        if (typeof msg.seed === "number") seed = msg.seed;
        const solverArgs = msg.solver_args ?? {};
        if (typeof solverArgs.generations === "number" && solverArgs.generations > 0) {
          generations = Math.floor(solverArgs.generations);
        }
        if (typeof solverArgs.population === "number" && solverArgs.population >= 10) {
          population = Math.floor(solverArgs.population);
        }
        const helloResp = {
          ok: true,
          solver_id: "fco-macro",
          solver_name: "FFXIV Craft Optimizer Web (5.21 GA Macro)",
          mode: "macro",
          device: "cpu",
          supported_actions: SUPPORTED_ACTIONS,
          version: "5.21-5e2dc8f",
          capabilities: {
            timing_sensitive: false,
            compute_profile: "heap_managed",
            memory_profile: "low",
            prefers_isolated_process: false,
          },
        };
        if (reqId !== undefined) helloResp.req_id = reqId;
        emit(helloResp);
      } else if (op === "solve_macro") {
        const caseObj = msg.case ?? {};
        const check = checkSupported(caseObj);
        if (!check.supported) {
          emit({
            req_id: reqId,
            ok: true,
            supported: false,
            reason: check.reason,
            actions: [],
          });
          continue;
        }

        try {
          const r = caseObj.recipe;
          const c = caseObj.crafter;
          const jobCode = String(r.job ?? "CRP").toUpperCase();
          const cls = JOB_FULL_NAME[jobCode] ?? "Carpenter";
          const crafterLevel = Number(c.level);
          const baseLevel = Number(r.class_job_level ?? crafterLevel);
          const hasManipulation = Boolean(c.manipulation);

          const settings = {
            seed,
            maxLength: Math.min(Number(caseObj.max_steps ?? 50), 50),
            maxTricksUses: 0,
            reliabilityPercent: 100,
            useConditions: false,
            algorithm: "eaComplex",
            debug: false,
            crafter: {
              level: crafterLevel,
              craftsmanship: Number(c.craftsmanship),
              control: Number(c.control),
              cp: Number(c.max_cp),
              specialist: Boolean(c.specialist),
              actions: buildActionPool(crafterLevel, baseLevel, hasManipulation),
            },
            recipe: {
              cls,
              baseLevel,
              level: Number(r.recipe_level),
              difficulty: Number(r.max_progress),
              durability: Number(r.max_durability),
              startQuality: Number(r.initial_quality ?? 0),
              maxQuality: Math.max(1, Number(r.max_quality ?? 0)),
              suggestedCraftsmanship: r.suggested_craftsmanship || undefined,
              suggestedControl: r.suggested_control || undefined,
            },
            sequence: [],
            solver: {
              population,
              generations,
              penaltyWeight: 10000,
            },
          };

          const t0 = performance.now();
          const sandbox = createWorkerSandbox();
          const res = sandbox.run(settings);
          const wallMs = performance.now() - t0;

          const rawSeq = Array.isArray(res.bestSequence) ? res.bestSequence : [];
          const actions = [];
          const legacySeen = [];
          for (const shortName of rawSeq) {
            if (shortName === "dummyAction") continue;
            const canon = ACTION_MAP[shortName] ?? shortName;
            actions.push(canon);
            if (REMOVED_LEGACY_ACTIONS.has(canon) && !legacySeen.includes(canon)) {
              legacySeen.push(canon);
            }
          }

          const resp = {
            req_id: reqId,
            ok: true,
            supported: true,
            actions,
            solve_wall_ms: Math.round(wallMs * 1000) / 1000,
            iterations: generations * population,
          };
          if (legacySeen.length > 0) {
            resp.notes = `contains_5.x_removed_actions:${legacySeen.join(",")}`;
          }
          emit(resp);
        } catch (err) {
          console.error(`[fco] error on req_id=${reqId}:`, err);
          emit({
            req_id: reqId,
            ok: false,
            supported: true,
            error: String(err?.message ?? err),
            actions: [],
          });
        }
      } else if (op === "shutdown") {
        const resp = { ok: true };
        if (reqId !== undefined) resp.req_id = reqId;
        emit(resp);
        return;
      } else {
        emit({ req_id: reqId, ok: false, error: `unsupported_op: ${op}` });
      }
    }
  }
}

main();
