#!/usr/bin/env bun
/**
 * NDJSON v1 macro adapter for Teamcraft crafting-solver (Patch 6.0 cutoff, abandoned).
 * Uses pinned @ffxiv-teamcraft/simulator@3.0.6 from solvers/classic-and-legacy/teamcraft/smoke
 * without modifying upstream source.
 */

import { Solver } from "../../../solvers/classic-and-legacy/teamcraft/crafting-solver/src/solver";
import { CrafterStats, CraftingJob } from "@ffxiv-teamcraft/simulator";

const JOB_MAP: Record<string, number> = {
  CRP: CraftingJob.CRP,
  BSM: CraftingJob.BSM,
  ARM: CraftingJob.ARM,
  GSM: CraftingJob.GSM,
  LTW: CraftingJob.LTW,
  WVR: CraftingJob.WVR,
  ALC: CraftingJob.ALC,
  CUL: CraftingJob.CUL,
};

const ACTION_RENAME: Record<string, string> = {
  MastersMend: "MasterMend",
  WasteNotII: "WasteNot2",
};

const INTERNAL_SKIP = new Set(["RemoveFinalAppraisal"]);
const REMOVED_7X_ACTIONS = new Set(["FocusedSynthesis", "FocusedTouch"]);

const SUPPORTED_ACTIONS = [
  "BasicSynthesis",
  "CarefulSynthesis",
  "PrudentSynthesis",
  "RapidSynthesis",
  "Groundwork",
  "MuscleMemory",
  "IntensiveSynthesis",
  "BasicTouch",
  "StandardTouch",
  "AdvancedTouch",
  "HastyTouch",
  "ByregotsBlessing",
  "PreciseTouch",
  "PrudentTouch",
  "TrainedEye",
  "PreparatoryTouch",
  "Reflect",
  "TrainedFinesse",
  "TricksOfTheTrade",
  "MasterMend",
  "Manipulation",
  "WasteNot",
  "WasteNot2",
  "GreatStrides",
  "Innovation",
  "Veneration",
  "FinalAppraisal",
  "Observe",
  "HeartAndSoul",
  "CarefulObservation",
  "DelicateSynthesis",
];

function parsePatch(patchStr: unknown): [number, number] | null {
  if (!patchStr) return null;
  const m = String(patchStr).match(/^\s*(\d+)\.(\d+)/);
  if (!m) return null;
  const major = parseInt(m[1], 10);
  const minor100 = parseInt(m[2].padEnd(2, "0").slice(0, 2), 10);
  return [major, minor100];
}

function checkSupported(caseObj: any): { supported: boolean; reason?: string } {
  const recipe = caseObj?.recipe ?? {};
  const crafter = caseObj?.crafter ?? {};
  const patch = parsePatch(caseObj?.patch);
  const level = Number(crafter.level ?? 0);
  const isExpert = Boolean(recipe.is_expert);
  const isCosmic = Boolean(recipe.is_cosmic);

  if (isExpert || isCosmic || level > 90) {
    return { supported: false, reason: "cutoff_patch_6.0_abandoned" };
  }
  if (patch !== null && (patch[0] > 6 || (patch[0] === 6 && patch[1] > 0))) {
    return { supported: false, reason: "cutoff_patch_6.0_abandoned" };
  }
  if (level <= 0) {
    return { supported: false, reason: "invalid_crafter_level" };
  }
  return { supported: true };
}

function emit(obj: unknown): void {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

function parseCliArgs(argv: string[]) {
  let populationSize = 40;
  let stripRemoved = false;
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--population" && argv[i + 1]) {
      populationSize = Math.max(4, parseInt(argv[++i], 10) || 40);
      if (populationSize % 2 === 1) populationSize += 1;
    } else if (a === "--strip-removed") {
      stripRemoved = true;
    }
  }
  return { populationSize, stripRemoved };
}

async function main() {
  const cli = parseCliArgs(process.argv.slice(2));
  let populationSize = cli.populationSize;
  let stripRemoved = cli.stripRemoved;

  const decoder = new TextDecoder();
  let buffer = "";

  for await (const chunk of Bun.stdin.stream()) {
    buffer += decoder.decode(chunk, { stream: true });
    let nlIdx: number;
    while ((nlIdx = buffer.indexOf("\n")) !== -1) {
      const line = buffer.slice(0, nlIdx).trim();
      buffer = buffer.slice(nlIdx + 1);
      if (!line) continue;

      let msg: any;
      try {
        msg = JSON.parse(line);
      } catch (err: any) {
        emit({ ok: false, error: `invalid_json: ${err?.message ?? err}` });
        continue;
      }

      const op = msg.op;
      const reqId = msg.req_id;

      if (op === "hello") {
        const solverArgs = msg.solver_args ?? {};
        if (typeof solverArgs.population === "number" && solverArgs.population >= 4) {
          populationSize = Math.floor(solverArgs.population);
          if (populationSize % 2 === 1) populationSize += 1;
        }
        if (typeof solverArgs.strip_removed === "boolean") {
          stripRemoved = solverArgs.strip_removed;
        }
        const helloResp: Record<string, unknown> = {
          ok: true,
          solver_id: "teamcraft-macro",
          solver_name: "Teamcraft crafting-solver (6.0 GA Macro)",
          mode: "macro",
          device: "cpu",
          supported_actions: SUPPORTED_ACTIONS,
          version: "1.3.2-sim3.0.6-6.0",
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
          const jobKey = String(r.job ?? "CRP").toUpperCase();
          const jobId = JOB_MAP[jobKey] ?? CraftingJob.CRP;
          const lvl = Number(c.level);
          const levels: [number, number, number, number, number, number, number, number] = [
            lvl, lvl, lvl, lvl, lvl, lvl, lvl, lvl,
          ];

          const maxQuality = Math.max(0, Number(r.max_quality ?? 0));
          const initialQuality = Math.max(0, Number(r.initial_quality ?? 0));
          const rawTargetQuality =
            r.target_quality !== undefined && r.target_quality !== null && Number(r.target_quality) > 0
              ? Number(r.target_quality)
              : maxQuality;
          const targetQuality = Math.min(maxQuality, Math.max(0, rawTargetQuality));
          const remainingQuality = Math.max(0, targetQuality - initialQuality);

          const tcRecipe: any = {
            id: String(caseObj.recipe_id ?? caseObj.id ?? "0"),
            job: jobId,
            rlvl: Number(r.recipe_level),
            durability: Number(r.max_durability),
            quality: remainingQuality,
            progress: Number(r.max_progress),
            lvl: Number(r.class_job_level ?? lvl),
            stars: Number(r.stars ?? 0),
            hq: r.can_hq === false ? 0 : 1,
            quickSynth: 0,
            controlReq: 0,
            craftsmanshipReq: 0,
            unlockId: 0,
            ingredients: [],
            yield: 1,
            expert: Boolean(r.is_expert),
            conditionsFlag: Number(r.conditions_flag ?? 15),
            progressDivider: Number(r.progress_divider ?? 100),
            qualityDivider: Number(r.quality_divider ?? 100),
            progressModifier: Number(r.progress_modifier ?? 100),
            qualityModifier: Number(r.quality_modifier ?? 100),
          };

          const stats = new CrafterStats(
            jobId,
            Number(c.craftsmanship),
            Number(c.control),
            Number(c.max_cp),
            Boolean(c.specialist),
            lvl,
            levels
          );

          const hqTarget = remainingQuality > 0 ? 100 : 1;
          const t0 = performance.now();
          const solver = new Solver(tcRecipe, stats, {
            populationSize,
            hqTarget,
          });
          if (!c.manipulation && lvl >= 65 && Array.isArray((solver as any).availableActions)) {
            (solver as any).availableActions = (solver as any).availableActions.filter(
              (act: any) => act?.constructor?.name !== "Manipulation"
            );
          }
          const rotation = solver.run();
          const wallMs = performance.now() - t0;

          const actions: string[] = [];
          const removedSeen: string[] = [];
          let droppedInternal = 0;

          for (const act of rotation) {
            const rawName = act.constructor.name;
            if (INTERNAL_SKIP.has(rawName)) {
              droppedInternal++;
              continue;
            }
            const canon = ACTION_RENAME[rawName] ?? rawName;
            if (REMOVED_7X_ACTIONS.has(canon)) {
              if (!removedSeen.includes(canon)) removedSeen.push(canon);
              if (stripRemoved) continue;
            }
            actions.push(canon);
          }

          const notes: string[] = [];
          if (removedSeen.length > 0) {
            notes.push(
              (stripRemoved ? "stripped_7.0_removed_actions:" : "contains_7.0_removed_actions:") +
                removedSeen.join(",")
            );
          }
          if (droppedInternal > 0) {
            notes.push(`dropped_internal_actions:${droppedInternal}`);
          }

          const resp: Record<string, unknown> = {
            req_id: reqId,
            ok: true,
            supported: true,
            actions,
            solve_wall_ms: Math.round(wallMs * 1000) / 1000,
            iterations: populationSize,
          };
          if (notes.length > 0) {
            resp.notes = notes.join("; ");
          }
          emit(resp);
        } catch (err: any) {
          console.error(`[teamcraft] error on req_id=${reqId}:`, err);
          emit({
            req_id: reqId,
            ok: false,
            supported: true,
            error: String(err?.message ?? err),
            actions: [],
          });
        }
      } else if (op === "shutdown") {
        const resp: Record<string, unknown> = { ok: true };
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
