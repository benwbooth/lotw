"""Guided execution: the smart model (me) authors precise steps; the local
model (goto policy) only does dumb A->B hops. This is the intended division of
labor — I decompose every hard/precise thing into a short step list; the policy
navigates between waypoints; I insert the exact action micro-instructions
(press UP at a door, A|UP to clear a ledge, DOWN to drop through an edge).

A step is one of:
  ("goto",  x_px, y_px, tol)          local model navigates to (x,y) within tol
  ("press", buttons, frames)          I hold `buttons` for N frames (exact)
  ("hold",  buttons, pred, maxf)      I hold `buttons` until pred(c) (my check)
  ("walk",  x_px, tol)                deterministic horizontal walk (composer)
  ("check", pred)                     assert pred(c) (else the step list fails)

run_guided returns (ok, i): ok=True if all steps satisfied, else the index that
failed — so I can see exactly where my decomposition needs refining.
"""

from __future__ import annotations

import sys

sys.path.insert(0, "agent")
from composer import A, B, DOWN, LEFT, NOP, RIGHT, UP  # noqa: E402,F401


def run_guided(c, ex, steps, guard=None, log=lambda *a: None):
    for i, step in enumerate(steps):
        kind = step[0]
        if kind == "goto":
            _, x, y, tol = step
            ex.run(c, x, y, room=(c.ram()[0x47], c.ram()[0x48]), tol=tol,
                   max_steps=320, guard=guard)
            s = c.state()
            d = abs(s["player_x_tile"] * 16 + s["player_x_fine"] - x) + abs(s["player_y"] - y)
            if d > tol + 12:
                log(f"  step{i} goto({x},{y}) MISS d={d}")
                return False, i
        elif kind == "walk":
            _, x, tol = step
            if not c.walk_to_px(x, tol=tol, max_frames=600):
                return False, i
        elif kind == "press":
            _, buttons, frames = step
            c.do(buttons, frames)
        elif kind == "hold":
            _, buttons, pred, maxf = step
            if not c.macro(buttons, pred, maxf):
                log(f"  step{i} hold until pred FAILED")
                return False, i
        elif kind == "check":
            if not step[1](c):
                log(f"  step{i} check FAILED")
                return False, i
        if guard is not None and guard(c):
            log(f"  step{i} guard tripped")
            return False, i
    return True, len(steps)
