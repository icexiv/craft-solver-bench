import os
import sys
import types
import time

REPO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "repo")
sys.path.insert(0, REPO_DIR)
# Config.py resolves config.ini relative to os.path.dirname(sys.argv[0])
sys.argv[0] = os.path.join(REPO_DIR, "FFxivCraftHelper.py")
os.chdir(REPO_DIR)

# Stub Windows-only TTS and ACT/Memory GetBall BEFORE importing solver_v2
tts_mod = types.ModuleType("core.Utils.TTS")
tts_mod.TTS = lambda s: None
sys.modules["core.Utils.TTS"] = tts_mod

from core.Simulator import Manager, Status, Role
Manager.managers_load()

# Scripted deterministic 5.3 Ishgard Stage-3 expert ball stream
BALL_CYCLE = [
    Manager.BallManager.WhiteBall,
    Manager.BallManager.GreenBall,
    Manager.BallManager.RedBall,
    Manager.BallManager.YellowBall,
    Manager.BallManager.WhiteBall,
    Manager.BallManager.BlueBall,
    Manager.BallManager.WhiteBall,
    Manager.BallManager.RedBall,
]
ball_idx = 0
def fake_get_ball():
    global ball_idx
    b = BALL_CYCLE[ball_idx % len(BALL_CYCLE)]
    ball_idx += 1
    return b

getball_mod = types.ModuleType("core.Utils.GetBall")
getball_mod.get_ball = fake_get_ball
sys.modules["core.Utils.GetBall"] = getball_mod

from core.Utils import Config, Logger
Config.config.configparser.set("MemoryFixStatus", "open", "False")
Config.config.configparser.set("Log", "open", "False")
Config.config.configparser.set("TTS", "open", "False")
Config.config.configparser.set("AutoTerminator", "open", "False")
Logger.Logger.hideTag("Math")

from solver_v2.Solver import Solver
import solver_v2.Solver as solver_mod
solver_mod.time.sleep = lambda _s: None

t0 = time.perf_counter()
solver = Solver()
rec = solver("start")
steps = []
max_steps = 60
while rec is not None and rec != "terminate" and len(steps) < max_steps:
    steps.append((solver.on_stage, solver.status.ball.name, rec))
    if rec not in Manager.SkillManager:
        break
    rec = solver(f"use {rec} 成功")
    if solver.status.is_finish() or solver.status.currentDurability <= 0:
        break

dt_ms = round((time.perf_counter() - t0) * 1000)
st = solver.status
print("=== FFxivPythonCraft Standalone Smoke ===")
print(f"elapsed_ms={dt_ms}, steps={len(steps)}, final_stage={solver.on_stage}, last_rec={rec}")
print(f"progress={st.currentProgress}/{st.target.maxProgress}, quality={st.currentQuality}/{st.target.maxQuality}, dur={st.currentDurability}/{st.target.maxDurability}, cp={st.currentCp}/{st.player.maxCp}")
print("actions:", [x[2] for x in steps])
