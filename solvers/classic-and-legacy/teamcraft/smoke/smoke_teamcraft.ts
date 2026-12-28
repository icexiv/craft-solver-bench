import { Solver } from '../crafting-solver/src/solver';
import { Simulation, CrafterStats, CraftingJob } from '@ffxiv-teamcraft/simulator';

// Lv90 Endwalker recipe from teamcraft/crafting-solver/test/solver.spec.ts
const recipe: any = {
  id: '34555',
  job: 14,
  rlvl: 560,
  durability: 80,
  quality: 5200,
  progress: 1000,
  lvl: 90,
  stars: 0,
  hq: 1,
  quickSynth: 1,
  controlReq: 0,
  craftsmanshipReq: 0,
  unlockId: 0,
  ingredients: [],
  yield: 1,
  expert: false,
  conditionsFlag: 15,
  progressDivider: 130,
  qualityDivider: 115,
  progressModifier: 90,
  qualityModifier: 80,
};
const stats = new CrafterStats(CraftingJob.ALC, 2659, 2803, 548, true, 90, [90, 90, 90, 90, 90, 90, 90, 90]);

const t0 = performance.now();
const solver = new Solver(recipe, stats, { populationSize: 40, hqTarget: 100 });
const rotation = solver.run();
const dt = performance.now() - t0;

const sim = new Simulation(recipe, rotation, stats);
const res = sim.run(true);
console.log(JSON.stringify({
  elapsed_ms: Math.round(dt),
  steps: rotation.length,
  success: res.success,
  progress: `${res.simulation.progression}/${recipe.progress}`,
  quality: `${res.simulation.quality}/${recipe.quality}`,
  hqPercent: res.hqPercent,
  actions: rotation.map(a => a.constructor.name)
}, null, 2));
