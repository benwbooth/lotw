"""The composer's learned `goto` executor: ppo_goto2 driving legs one-shot.

Reproduces the training observation pipeline (grayscale -> 84x84 -> stack4 +
2 goal-direction planes) against a Composer's raw env, and rolls the trained
goal-conditioned policy toward a world target. Success = within `tol` px.
Replaces beam search for navigation legs; the composer falls back to search
when a leg is out of the policy's league.
"""

from __future__ import annotations

import collections

import numpy as np
import torch

from lotw_gym import ACTIONS
from train_ppo import Agent

ROOM_W, ROOM_H = 1024, 192


class GotoExecutor:
    def __init__(self, checkpoint: str = "agent/runs/ppo_goto2.pt", seed: int = 0,
                 device: str | None = None, greedy: bool = False, no_attack: bool = False):
        # greedy=True picks argmax action (deterministic, less spurious jitter/
        # jumping); False samples the policy (more exploratory/robust in search).
        # no_attack=True masks any B (attack) action out of the policy — the
        # policy stays stochastic (robust) but never fires magic during nav.
        self.greedy = greedy
        # ACTIONS indices whose button mask includes B (bit 2) — masked when no_attack.
        self._attack_idx = [i for i, a in enumerate(ACTIONS) if isinstance(a, int) and (a & 2)]
        self.no_attack = no_attack
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        ck = torch.load(checkpoint, map_location="cpu", weights_only=False)
        self.agent = Agent(len(ACTIONS), in_ch=6).to(self.device)
        self.agent.load_state_dict(ck["model"])
        self.agent.eval()
        self.rng = np.random.default_rng(seed)
        # Per-executor torch generator so action sampling is DETERMINISTIC per seed
        # (Categorical.sample() used torch's global rng, making route_to_room
        # non-reproducible — different landing every run, so retries couldn't be
        # replayed). With this, seed N always yields the same route.
        self._gen = torch.Generator(device=self.device).manual_seed(int(seed) + 1)
        self.frames: collections.deque = collections.deque(maxlen=4)

    # ---- observation pipeline (must match train_ppo.make_env) ----
    def _gray84(self, c) -> np.ndarray:
        # Must match training exactly: gym GrayscaleObservation (luma weights)
        # then ResizeObservation (cv2 INTER_AREA). A mean+strided approximation
        # here cost ~40 points of success rate.
        import cv2
        raw = np.frombuffer(c.env.render(), np.uint8).reshape(240, 256, 3)
        g = cv2.cvtColor(raw, cv2.COLOR_RGB2GRAY)
        return cv2.resize(g, (84, 84), interpolation=cv2.INTER_AREA)

    def _obs(self, c, goal) -> np.ndarray:
        self.frames.append(self._gray84(c))
        while len(self.frames) < 4:
            self.frames.append(self.frames[-1])
        (gx, gy), (grx, gry) = goal
        s = c.state()
        px = s["player_x_tile"] * 16 + s["player_x_fine"]
        dx = (grx - s["map_screen_x"]) * ROOM_W + (gx - px)
        dy = (gry - s["map_screen_y"]) * ROOM_H + (gy - s["player_y"])
        p = np.empty((2, 84, 84), np.uint8)
        p[0] = int((max(-1.0, min(1.0, dx / 512)) + 1) / 2 * 255)
        p[1] = int((max(-1.0, min(1.0, dy / 192)) + 1) / 2 * 255)
        return np.concatenate([np.stack(self.frames), p], axis=0)

    @staticmethod
    def dist(c, goal) -> float:
        (gx, gy), (grx, gry) = goal
        s = c.state()
        px = s["player_x_tile"] * 16 + s["player_x_fine"]
        return (abs((s["map_screen_x"] - grx) * ROOM_W + (px - gx))
                + abs((s["map_screen_y"] - gry) * ROOM_H + (s["player_y"] - gy)))

    def run(self, c, x_px: int, y_px: int, room: tuple[int, int] | None = None,
            tol: int = 16, max_steps: int = 384, frame_skip: int = 4,
            guard=None) -> bool:
        """Drive composer `c` toward (x_px, y_px) in `room` (default: current).
        Appends the policy's inputs to the log; True on arrival within `tol`."""
        s = c.state()
        room = room or (s["map_screen_x"], s["map_screen_y"])
        goal = ((x_px, y_px), room)
        self.frames.clear()
        for _ in range(max_steps):
            if self.dist(c, goal) <= tol:
                return True
            o = torch.tensor(self._obs(c, goal), dtype=torch.float32).unsqueeze(0).to(self.device)
            with torch.no_grad():
                logits = self.agent.actor(self.agent.features(o))
            if self.no_attack and self._attack_idx:
                logits[:, self._attack_idx] = -1e9      # never fire magic while navigating
            a = (logits.argmax(-1).item() if self.greedy
                 else torch.multinomial(torch.softmax(logits, dim=-1), 1, generator=self._gen).item())
            c.do(ACTIONS[a], frame_skip)
            if guard is not None and guard(c):
                return False
        return self.dist(c, goal) <= tol
