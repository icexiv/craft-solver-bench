import fs from 'fs';
import path from 'path';
import vm from 'vm';

const appDir = path.resolve(import.meta.dir, 'ffxiv-craft-opt-web/app');
const ctx = vm.createContext({
  console,
  setTimeout,
  clearTimeout,
});
ctx.self = ctx;
ctx.window = ctx;

let finalResult = null;
ctx.importScripts = (...files) => {
  for (const rel of files) {
    const full = path.resolve(appDir, 'js/solver', rel);
    vm.runInContext(fs.readFileSync(full, 'utf8'), ctx, { filename: full });
  }
};
ctx.postMessage = (msg) => {
  if (msg.progress) {
    if (msg.progress.generationsCompleted < msg.progress.maxGenerations) {
      ctx.onmessage({ data: 'rungen' });
    } else {
      ctx.onmessage({ data: 'finish' });
    }
  } else if (msg.success) {
    finalResult = msg.success;
  } else if (msg.error) {
    throw new Error('FCO solver error: ' + JSON.stringify(msg.error));
  }
};

const workerPath = path.resolve(appDir, 'js/solver/worker.js');
vm.runInContext(fs.readFileSync(workerPath, 'utf8'), ctx, { filename: workerPath });

// Shadowbringers 5.2 Lv80 rlvl 480 (Neo-Ishgardian 3-star, 5.2 cutoff)
const settings = {
  seed: 42,
  maxLength: 0,
  maxTricksUses: 0,
  reliabilityPercent: 100,
  useConditions: false,
  algorithm: 'eaComplex',
  debug: false,
  crafter: {
    level: 80,
    craftsmanship: 2500,
    control: 2450,
    cp: 540,
    specialist: false,
    actions: [
      'muscleMemory', 'reflect', 'basicSynth2', 'carefulSynthesis', 'groundwork',
      'delicateSynthesis', 'basicTouch', 'standardTouch', 'prudentTouch',
      'preparatoryTouch', 'byregotsBlessing', 'mastersMend', 'wasteNot',
      'wasteNot2', 'manipulation', 'veneration', 'innovation', 'greatStrides',
      'innerQuiet', 'observe', 'focusedSynthesis', 'focusedTouch'
    ]
  },
  recipe: {
    cls: 'Carpenter',
    baseLevel: 80,
    level: 480,
    difficulty: 6178,
    durability: 70,
    startQuality: 0,
    maxQuality: 36208,
    suggestedCraftsmanship: 2480,
    suggestedControl: 2195
  },
  sequence: [],
  solver: {
    population: 100,
    generations: 40,
    penaltyWeight: 10000
  }
};

const t0 = performance.now();
ctx.onmessage({ data: { start: settings } });
const dt = performance.now() - t0;

const synth = ctx.state.synthNoConditions;
const states = ctx.MonteCarloSequence(ctx.state.hof.entries[0], ctx.NewStateFromSynth(synth), true, 'skipUnusable', false, false);
const last = states[states.length - 1];
console.log(JSON.stringify({
  elapsed_ms: Math.round(dt),
  generations: settings.solver.generations,
  population: settings.solver.population,
  steps: finalResult.bestSequence.length,
  progress: `${last.progressState}/${settings.recipe.difficulty}`,
  quality: `${last.qualityState}/${settings.recipe.maxQuality}`,
  durability: `${last.durabilityState}/${settings.recipe.durability}`,
  cp: `${last.cpState}/${settings.crafter.cp}`,
  hqPercent: ctx.hqPercentFromQuality(last.qualityState / settings.recipe.maxQuality * 100),
  feasible: last.checkViolations(),
  sequence: finalResult.bestSequence
}, null, 2));
