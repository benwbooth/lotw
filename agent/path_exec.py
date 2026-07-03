"""Deterministic, plan-driven path executor — the antidote to the twitchy
stochastic policy. Navigation is a *planning* problem: room_nav BFS over the
real collision grid gives an exact tile path; here we execute it with COMMITTED
inputs (hold one direction until the waypoint), so every input has a reason —
walk toward the next cell, float up (Pochi levitation) only where the path
rises, fall where it descends. No sampling, no search: natural, intentional
movement. The trained policy stays only as a fallback where the grid model is
incomplete.
"""
from __future__ import annotations
import collections

import room_nav
from composer import A, UP, DOWN, LEFT, RIGHT, NOP


def cell(c):
    s = c.state(); return (s["player_x_tile"], s["player_y"] // 16)


def room(c):
    r = c.ram(); return (r[0x47], r[0x48])


def plan(grid, start, target):
    """BFS over the collision model -> shortest cell path [(col,row), ...] from
    start to target (excluding start), or None. Uses room_nav.neighbors so the
    path only steps where the player can actually walk/jump/climb/fall."""
    q = collections.deque([start]); prev = {start: None}
    while q:
        cur = q.popleft()
        if cur == target:
            out = []; x = cur
            while prev[x] is not None:
                out.append(x); x = prev[x]
            return out[::-1]
        for nc, nr, _mv in room_nav.neighbors(grid, *cur):
            if 0 <= nr < 12 and (nc, nr) not in prev:
                prev[(nc, nr)] = cur; q.append((nc, nr))
    return None


def _step_toward(c, tc, tr, levitate):
    """One committed action moving the player toward cell (tc,tr). For a rising
    move a levitating char (Pochi) floats (A|UP); a jumper would need A. For a
    descending move we DON'T press A (that would float) — walk/fall by gravity,
    or hold DOWN to climb down a ladder. Same-row -> just walk."""
    cc, cr = cell(c)
    hor = RIGHT if tc > cc else LEFT if tc < cc else 0
    if tr < cr:                                  # need to go UP
        return (A | UP | hor) if levitate else (A | hor if hor else A)
    if tr > cr:                                  # need to go DOWN
        return hor if hor else DOWN              # walk off / climb down (no float)
    return hor if hor else NOP                   # same row: walk


def follow(c, target, rmxy=None, levitate=True, max_frames_per_cell=48, guard=None, log=None):
    """Deterministically drive `c` along the planned path to cell `target` in
    room `rmxy` (default current). Holds each committed action until the cell is
    reached (or it stalls), which reads as smooth, purposeful motion. Returns
    True on arrival."""
    rmxy = rmxy or room(c)
    grid = room_nav.load(*rmxy)
    path = plan(grid, cell(c), target)
    if not path:
        return False
    for (tc, tr) in path:
        stalls = 0
        for _ in range(max_frames_per_cell):
            if guard is not None and guard(c):
                return False
            if room(c) != rmxy:
                return cell(c) == target
            cc, cr = cell(c)
            if (cc, cr) == (tc, tr):
                break
            before = (c.state()["player_x_tile"] * 16 + c.state()["player_x_fine"], c.state()["player_y"])
            c.do(_step_toward(c, tc, tr, levitate), 1)
            after = (c.state()["player_x_tile"] * 16 + c.state()["player_x_fine"], c.state()["player_y"])
            if abs(after[0] - before[0]) + abs(after[1] - before[1]) < 1:
                stalls += 1
                if stalls > 6:        # wall/edge: give up on this cell, re-plan next
                    break
            else:
                stalls = 0
        # re-plan from the actual cell (physics may have carried us past/short)
        if room(c) != rmxy:
            return cell(c) == target
        if cell(c) != target and (cell(c)[0], cell(c)[1]) != (tc, tr):
            np_ = plan(grid, cell(c), target)
            if np_ is None:
                break
    return cell(c) == target
