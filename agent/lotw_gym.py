"""Gymnasium environment wrapping the `lotw_env` PyO3 extension.

- **Observation**: the RGB frame `(H, W, 3) uint8` — the agent's ONLY input.
- **Action**: `Discrete` over a curated set of NES button combos (`ACTIONS`).
- **Reward**: a pluggable `reward_fn(state, prev_state, ram) -> float`; default is
  total motion (a robust "did it move" signal — good for the first objective).
- **Checkpoint**: an input prefix (a deterministic save-state). `reset()` reboots
  and fast-forwards there (cheap), so episodes start mid-game where the character
  is actually controllable.

The policy sees only the frame; `state`/`ram` (privileged) are for the reward only.
For RL throughput build the extension in release (`maturin develop --release`).
"""

from __future__ import annotations

import os

import gymnasium as gym
import numpy as np
from gymnasium import spaces

import lotw_env

# Curated discrete action set (hardware controller bytes). Small + meaningful keeps
# exploration tractable vs the full 256-value byte space.
ACTIONS: list[int] = [
    0,                              # 0  NOOP
    lotw_env.RIGHT,                 # 1  walk right
    lotw_env.LEFT,                  # 2  walk left
    lotw_env.RIGHT | lotw_env.A,    # 3  run-jump right
    lotw_env.LEFT | lotw_env.A,     # 4  run-jump left
    lotw_env.A,                     # 5  jump
    lotw_env.B,                     # 6  attack (magic)
    lotw_env.UP,                    # 7  up (ladders / doors / portraits)
    lotw_env.DOWN,                  # 8  down (ladders)
    lotw_env.RIGHT | lotw_env.B,    # 9  walk right + attack
    lotw_env.A | lotw_env.UP,               # 10 float up (Pochi levitation)
    lotw_env.A | lotw_env.UP | lotw_env.LEFT,   # 11 float up-left
    lotw_env.A | lotw_env.UP | lotw_env.RIGHT,  # 12 float up-right
]


def load_replay(path: str) -> bytes:
    """Expand a `frame <count> <buttons...>` replay fixture into one byte/frame.
    Falls back to reading the file as a raw one-byte-per-frame input log (some
    fixtures are saved as raw bytes rather than the text format)."""
    bit = {"A": 1, "B": 2, "select": 4, "start": 8, "up": 16, "down": 32, "left": 64, "right": 128}
    raw = open(path, "rb").read()
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return raw                       # raw byte-per-frame input log
    if "frame " not in text:
        return raw
    out = bytearray()
    for line in text.splitlines():
        toks = line.split("#", 1)[0].split()
        if len(toks) < 2 or toks[0] != "frame":
            continue
        b = 0
        for name in toks[2:]:
            b |= bit.get(name, 0)
        out += bytes([b]) * int(toks[1])
    return bytes(out)


def motion_reward(state: dict, prev: dict, ram: bytes) -> float:
    """Total movement this step (room/scroll/tile/y). Robust default objective."""
    return float(
        abs(state["map_screen_x"] - prev["map_screen_x"]) * 256
        + abs(state["scroll_pixel_x"] - prev["scroll_pixel_x"]) * 4
        + abs(state["player_x_tile"] - prev["player_x_tile"])
        + abs(state["player_y"] - prev["player_y"])
    )


def screen_of(state: dict) -> tuple:
    """The labyrinth screen (room) the player is on."""
    return (state["map_screen_x"], state["map_screen_y"])


def cell_of(state: dict) -> tuple:
    """A position cell: screen + quantized within-screen (2-tile column, 16px row).
    New cells = genuinely new ground, so it can't be farmed by jittering, but the
    grid is fine enough (~8 cols × ~16 rows per screen) to give a dense, climbable
    "cover the room / find the exit" signal."""
    return (
        state["map_screen_x"],
        state["map_screen_y"],
        state["player_x_tile"] >> 1,
        state["player_y"] >> 4,
    )


class LotwEnv(gym.Env):
    metadata = {"render_modes": ["rgb_array"], "render_fps": 60}

    def __init__(
        self,
        rom: str = "rom/lotw.nes",
        checkpoint: bytes = b"",
        reward_fn=motion_reward,
        reward_mode: str = "motion",
        frame_skip: int = 4,
        max_steps: int = 1000,
        render_mode: str | None = "rgb_array",
    ):
        super().__init__()
        self._env = lotw_env.Lotw(rom)
        self.checkpoint = checkpoint
        self.reward_fn = reward_fn
        # "motion": stateless reward_fn (a movement smoke signal).
        # "explore": directed-exploration — reward reaching new ground (new
        #   labyrinth screens, and new coarse position cells within a screen). This
        #   is the first real objective: it maps directly onto route progress
        #   (P0 = "traverse right/down through the labyrinth") and can't be farmed
        #   by standing still or jittering the way total-motion can.
        self.reward_mode = reward_mode
        self.frame_skip = frame_skip
        self.max_steps = max_steps
        self.render_mode = render_mode
        self.action_space = spaces.Discrete(len(ACTIONS))
        self.observation_space = spaces.Box(0, 255, (lotw_env.FRAME_H, lotw_env.FRAME_W, 3), np.uint8)
        # Economy-of-movement shaping (goto/collect): small per-step costs so the
        # policy spends effort only when it earns progress. The progress term
        # (~tiles/step) easily overcomes these when a jump reaches a platform or
        # magic clears a blocker, but idle jumping/floating, gratuitous attacks,
        # wasted magic and taking damage net negative. Tunable via env vars.
        self.jump_coef = float(os.environ.get("LOTW_JUMP_COEF", "0.03"))    # A: jump / Pochi float
        self.attack_coef = float(os.environ.get("LOTW_ATTACK_COEF", "0.01"))  # B: attack swing
        self.magic_coef = float(os.environ.get("LOTW_MAGIC_COEF", "0.5"))   # per point of magic spent
        self.dmg_coef = float(os.environ.get("LOTW_DMG_COEF", "0.6"))       # per HP lost (hazards/enemies)
        # Commitment: penalize flipping horizontal direction (the twitchy
        # left-right-left "seizure"). A genuinely needed turn is paid back by
        # progress; pure jitter is not. This is the main naturalness lever.
        self.reversal_coef = float(os.environ.get("LOTW_REVERSAL_COEF", "0.15"))
        self._steps = 0
        self._prev: dict = {}
        self._seen_screens: set = set()
        self._seen_cells: set = set()

    def _obs(self) -> np.ndarray:
        return np.frombuffer(self._env.render(), np.uint8).reshape(
            lotw_env.FRAME_H, lotw_env.FRAME_W, 3
        ).copy()

    def _pos(self, st) -> tuple:
        """World position in pixels (room-relative x, y)."""
        return (st["player_x_tile"] * 16 + st["player_x_fine"], st["player_y"])

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        cp = (options or {}).get("checkpoint", self.checkpoint)
        # O(1) reset via save-state cache: the first reset per checkpoint replays
        # the prefix once and snapshots it; every later reset restores in place
        # (a 14k-frame replay per episode would otherwise dominate training time).
        if not hasattr(self, "_cp_snaps"):
            self._cp_snaps = {}
        snap = self._cp_snaps.get(cp)
        if snap is not None:
            self._env.load_state(snap)
        elif hasattr(self._env, "save_state"):
            self._env.reset_replay(cp)
            self._cp_snaps[cp] = self._env.save_state()
        else:
            self._env.reset_replay(cp)  # old build without fast snapshots
        self._steps = 0
        self._prev = self._env.state()
        # Seed coverage with the start location so it earns no reward.
        self._seen_screens = {screen_of(self._prev)}
        self._seen_cells = {cell_of(self._prev)}
        if self.reward_mode == "escape":
            p = self._prev
            self._prev_worldx = p["map_screen_x"] * 1024 + (p["player_x_tile"] * 16 + p["player_x_fine"])
            self._prev_mag = self._env.ram()[0x59]
            self._prev_hdir = 0
            self._start_screen = (p["map_screen_x"], p["map_screen_y"])
            self._ride_hi = p["player_y"]
        if self.reward_mode == "goto":
            # Scout a goal that is reachable BY CONSTRUCTION: run a random
            # rollout (movement-biased, actions held in bursts so it actually
            # travels), record where it ends, deterministically reset back.
            # Resample until the goal is a real journey (>= 48 px away).
            # ACTIONS index pools for the scout. Random rollouts fall (gravity),
            # so goals land below/beside and the policy never learns to climb.
            # Half the scouts are UP-biased (index 7=UP, 5=A/jump) so goals land
            # ABOVE — forcing the policy to learn ladder ascents.
            # A|UP float (10) + diagonals (11,12) = Pochi's ascent; plain UP (7)
            # = ladders. Mix both so up-goals are generated for any character.
            climb_pool = [10, 10, 7, 12, 11, 5, 1, 2, 8]
            walk_pool = list(range(1, len(ACTIONS)))
            for _attempt in range(6):
                pool = climb_pool if self.np_random.random() < 0.5 else walk_pool
                n = int(self.np_random.integers(40, 200))
                a = 0
                for i in range(n):
                    if i % 6 == 0:  # hold each choice ~6 steps: coherent travel
                        a = ACTIONS[int(self.np_random.choice(pool))]
                    for _ in range(self.frame_skip):
                        self._env.advance(a)
                    st = self._env.state()
                    if st["character_index"] > 4 or st["map_screen_y"] == 16:
                        break
                gs = self._env.state()
                ok = gs["character_index"] <= 4 and gs["map_screen_y"] != 16
                self.goal = (self._pos(gs), (gs["map_screen_x"], gs["map_screen_y"]))
                self._env.reset_replay(cp)
                self._prev = self._env.state()
                self._gdist = self._goal_dist(self._prev)
                if ok and self._gdist >= 48:
                    break
            self._hp = self._env.ram()[0x58]     # HP watch for the hazard penalty
            self._prev_mag = self._env.ram()[0x59]  # magic watch for the waste penalty
            self._prev_hdir = 0                  # last horizontal heading (commitment)
            return self._obs(), {"state": self._prev,
                                 "goal_delta": self.goal_delta(self._prev)}
        if self.reward_mode == "collect":
            # "collect" skill = goto a chest and OPEN it. The goal is the live
            # $e9 locked-chest object; reward is goto-style progress PLUS a big
            # payout on inventory increment (the chest actually opened, possibly
            # after breaking blocks / touching with a key). Warm-starts from the
            # goto policy (identical observation); it just learns the last step:
            # break-through + open at the goal instead of merely arriving.
            r = self._env.ram()
            chest = None
            for slot in range(12):
                o = 0x400 + slot * 16
                if r[o + 1] != 0 and r[o] == 0xe9:
                    chest = (r[o + 0xD] * 16 + 8, r[o + 0xE]); break
            gs = self._prev
            self.goal = (chest or self._pos(gs), (gs["map_screen_x"], gs["map_screen_y"]))
            self._gdist = self._goal_dist(self._prev)
            self._inv0 = sum(r[0x60 + i] for i in range(16))
            self._hp = r[0x58]
            self._prev_mag = r[0x59]
            self._prev_hdir = 0
            return self._obs(), {"state": self._prev,
                                 "goal_delta": self.goal_delta(self._prev)}
        return self._obs(), {"state": self._prev}

    def _effort_penalty(self, a: int) -> float:
        """Economy-of-movement cost for this frame's action `a` (raw NES button
        mask): magic actually spent this step, plus a small cost for pressing
        A (jump / Pochi float) or B (attack). Overcome by real progress, so the
        policy keeps the *purposeful* jumps/magic and drops the spurious ones."""
        mag = self._env.ram()[0x59]
        mag_lost = max(0, self._prev_mag - mag)
        self._prev_mag = mag
        pen = self.magic_coef * mag_lost
        if a & 0x01:  # A = jump / levitation float
            pen += self.jump_coef
        if a & 0x02:  # B = attack
            pen += self.attack_coef
        hdir = 1 if (a & 0x80) else -1 if (a & 0x40) else 0   # RIGHT=0x80, LEFT=0x40
        if hdir != 0:
            if self._prev_hdir != 0 and hdir != self._prev_hdir:
                pen += self.reversal_coef                    # penalize a direction flip
            self._prev_hdir = hdir
        return pen

    def _goal_dist(self, st) -> float:
        (gx, gy), (grx, gry) = self.goal
        px, py = self._pos(st)
        # rooms are 1024x192 px; add room offsets for a global distance
        dx = (st["map_screen_x"] - grx) * 1024 + (px - gx)
        dy = (st["map_screen_y"] - gry) * 192 + (py - gy)
        return abs(dx) + abs(dy)

    def step(self, action):
        a = ACTIONS[int(action)]
        done = False
        for _ in range(self.frame_skip):  # act every `frame_skip` frames
            done = self._env.advance(a)
            if done:
                break
        state = self._env.state()
        self._steps += 1
        # character_index 0..4 = a playable family member; anything else means the
        # character died / returned to the title-select screen. Treat that as
        # terminal — correct RL semantics, and it keeps the agent out of the
        # character-select screen, where holding A on a non-selectable tile spins
        # the game loop with no frame yield (a faithful reproduction of an original
        # freeze that can't be interrupted once entered).
        left_gameplay = state["character_index"] > 4

        # Surfacing check (labyrinth modes): map_screen_y == 16 is the hub row
        # (overworld strip / menus), i.e. the agent LEFT the labyrinth.
        surfaced = state["map_screen_y"] == 16

        if self.reward_mode == "explore":
            screen, cell = screen_of(state), cell_of(state)
            if screen not in self._seen_screens:
                reward = 5.0            # a whole new room reached (the real goal)
                self._seen_screens.add(screen)
            elif cell not in self._seen_cells:
                reward = 0.2            # new ground within a known room
            else:
                reward = -0.005         # mild efficiency pressure; easily overcome
            self._seen_cells.add(cell)  #   by exploring, so noop < move < explore
            if left_gameplay:
                reward = -1.0           # dying is a setback, not progress
        elif self.reward_mode == "escape":
            # Escape a trap room by crossing LEFT to the adjacent room. Dense
            # reward for leftward world-x progress + big payout on crossing left;
            # penalize dropping DOWN (back toward the pocket) or dying. This is
            # the reward that can learn dynamic enemy-riding (search can't).
            sx, sy = self._start_screen
            worldx = state["map_screen_x"] * 1024 + (state["player_x_tile"] * 16 + state["player_x_fine"])
            reward = (self._prev_worldx - worldx) / 16.0   # moving left = positive
            self._prev_worldx = worldx
            reward -= self._effort_penalty(a)
            # Exploration bonus for NEW cells: the leftward-progress term saturates
            # at the walled col ~12, so this is what pushes the policy to explore
            # UP/around (the enemy-ride detour) instead of parking at the wall.
            cur_cell = cell_of(state)
            if cur_cell not in self._seen_cells:
                reward += 0.5
                self._seen_cells.add(cur_cell)
            # Enemy-mount incentive: reward standing ON an enemy (Pochi is
            # contact-immune and rides enemies as platforms). This is the direct
            # precursor to the ride-up-and-over that gets past the walled col; a
            # bonus for climbing while mounted rewards the ride itself.
            ram = self._env.ram()
            px_t, py = state["player_x_tile"], state["player_y"]
            for slot in range(12):
                o = 0x400 + slot * 16
                if ram[o + 1] == 0 or ram[o] == 0xE9:      # inactive or a chest
                    continue
                ex_t, ey = ram[o + 0xD], ram[o + 0xE]
                if abs(px_t - ex_t) <= 1 and 0 <= (ey - py) <= 18:   # Pochi just above it
                    reward += 0.5
                    if py < getattr(self, "_ride_hi", 999):          # riding to a new height
                        self._ride_hi = py
                        reward += 1.0
                    break
            if state["map_screen_x"] < sx:                 # crossed LEFT out of the trap room
                reward = 20.0
                done = True
            elif (state["map_screen_x"], state["map_screen_y"]) != (sx, sy) and not left_gameplay:
                reward = -5.0                              # dropped/moved into a different (wrong) room
                done = True
            if left_gameplay or surfaced:
                reward = -8.0
            left_gameplay = left_gameplay or surfaced
        elif self.reward_mode == "goto":
            # Goal-conditioned navigation: dense progress toward the scouted
            # goal, big bonus on arrival. This trains the "go to (x,y)" skill
            # the composer needs as its executor.
            d = self._goal_dist(state)
            reward = (self._gdist - d) / 16.0       # progress, in tiles
            self._gdist = d
            # Hazard awareness: penalize HP lost this step (spikes/poison/contact).
            # Spikes are visible in the frame; this gives the policy a reason to
            # route around them instead of straight through. Damage can be large
            # (poison = 5), so this competes with the progress term as intended.
            hp = self._env.ram()[0x58]
            dmg = max(0, self._hp - hp)
            self._hp = hp
            reward -= self.dmg_coef * dmg
            reward -= self._effort_penalty(a)        # economy of movement
            if d < 16:
                reward = 10.0
                done = True                          # goal reached: episode ends
            if left_gameplay or surfaced:
                reward = -8.0                         # dying is a hard failure
            left_gameplay = left_gameplay or surfaced
        elif self.reward_mode == "collect":
            # Dense progress toward the chest, then a big payout when the
            # inventory actually grows (chest opened). Arrival alone is NOT the
            # goal — opening is — so distance never ends the episode.
            d = self._goal_dist(state)
            reward = (self._gdist - d) / 16.0
            self._gdist = d
            hp = self._env.ram()[0x58]
            dmg = max(0, self._hp - hp)
            self._hp = hp
            reward -= self.dmg_coef * dmg
            reward -= self._effort_penalty(a)        # economy of movement
            inv = sum(self._env.ram()[0x60 + i] for i in range(16))
            if inv > self._inv0:
                reward += 30.0                       # collected the item!
                done = True
            if left_gameplay or surfaced:
                reward = -8.0
            left_gameplay = left_gameplay or surfaced
        elif self.reward_mode == "explore_lab":
            # Labyrinth-only exploration. The plain "explore" policy discovered a
            # loophole: climb back UP the entry ladder and farm the big, safe
            # overworld strip for cell bonuses. Here only underground rooms
            # (map_screen_y != 16) earn anything, and surfacing ends the episode —
            # the objective is "explore the DUNGEON", so leaving it is done, not
            # a farm.
            screen, cell = screen_of(state), cell_of(state)
            if surfaced:
                reward = -1.0
            elif screen not in self._seen_screens:
                reward = 5.0
                self._seen_screens.add(screen)
            elif cell not in self._seen_cells:
                reward = 0.2
                self._seen_cells.add(cell)
            else:
                reward = -0.005
            self._seen_cells.add(cell)
            if left_gameplay:
                reward = -1.0
            left_gameplay = left_gameplay or surfaced
        else:
            reward = self.reward_fn(state, self._prev, self._env.ram())

        self._prev = state
        terminated = bool(done) or left_gameplay
        truncated = self._steps >= self.max_steps
        info = {"state": state, "screens": len(self._seen_screens), "cells": len(self._seen_cells)}
        if self.reward_mode in ("goto", "collect"):
            info["goal_delta"] = self.goal_delta(state)
        return self._obs(), reward, terminated, truncated, info

    def goal_delta(self, st) -> tuple:
        """Goal direction as (dx, dy) normalized to [-1, 1] (clipped)."""
        (gx, gy), (grx, gry) = self.goal
        px, py = self._pos(st)
        dx = (grx - st["map_screen_x"]) * 1024 + (gx - px)
        dy = (gry - st["map_screen_y"]) * 192 + (gy - py)
        return (max(-1.0, min(1.0, dx / 512)), max(-1.0, min(1.0, dy / 192)))

    def render(self):
        if self.render_mode == "rgb_array":
            return self._obs()
        return None
