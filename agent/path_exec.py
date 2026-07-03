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


def _neighbors_pochi(grid, c, r):
    """Pochi's real move set: walk L/R (then gravity settles), fall straight
    down, and — crucially — LEVITATE up through any clear vertical run (A|UP
    floats arbitrarily high, which room_nav's jump model doesn't capture). This
    yields clean straight-line paths (walk the floor, float straight up a gap)
    instead of jump-zigzags the executor can't follow."""
    W, H = room_nav.W, room_nav.H
    for dc in (-1, 1):                                   # walk, then fall to rest
        nc = c + dc
        if not room_nav.solid(grid, nc, r):
            yield nc, room_nav._settle(grid, nc, r)
    if not room_nav.solid(grid, c, r + 1):              # fall straight down
        yield c, room_nav._settle(grid, c, r + 1)
    if r - 1 >= 0 and not room_nav.solid(grid, c, r - 1):  # levitate up ONE tile
        yield c, r - 1                                     # (multi-tile climbs = a run of these)


def plan(grid, start, target, levitate=True):
    """BFS -> shortest cell path [(col,row), ...] from start to target
    (excluding start), or None. levitate=True uses Pochi's float-up move set for
    clean executable paths; False uses room_nav's jump/ladder model."""
    nbrs = _neighbors_pochi if levitate else (lambda g, c, r: ((nc, nr) for nc, nr, _ in room_nav.neighbors(g, c, r)))
    q = collections.deque([start]); prev = {start: None}
    while q:
        cur = q.popleft()
        if cur == target:
            out = []; x = cur
            while prev[x] is not None:
                out.append(x); x = prev[x]
            return out[::-1]
        for nc, nr in nbrs(grid, *cur):
            if 0 <= nr < room_nav.H and (nc, nr) not in prev:
                prev[(nc, nr)] = cur; q.append((nc, nr))
    return None


def _step_toward(c, tc, tr, levitate, f=0):
    """One committed action moving the player toward cell (tc,tr), frame index
    `f` for pulsing. Pochi climbs by PULSING A|UP (~2-on/2-off) — a held press
    just hovers — so a rising move alternates float/coast on a 4-frame cycle.
    Descending: no A (walk off / fall / climb down a ladder). Same row: walk."""
    cc, cr = cell(c)
    hor = RIGHT if tc > cc else LEFT if tc < cc else 0
    if tr < cr:                                  # go UP: pulse the levitation/jump
        if levitate:
            return (A | UP | hor) if (f % 4) < 2 else hor   # float on / coast (keep drifting)
        return (A | hor) if (f % 4) < 2 else hor
    if tr > cr:                                  # go DOWN
        return hor if hor else DOWN              # walk off / fall / climb down (no float)
    return hor if hor else NOP                   # same row: walk


def _micro_pool(dc, dr):
    """Small action pool aimed at an adjacent waypoint (dc,dr from current)."""
    hor = [RIGHT] if dc > 0 else [LEFT] if dc < 0 else []
    if dr < 0:      # up: pulse the float
        base = [A | UP] + [A | UP | h for h in hor] + [NOP] + hor
    elif dr > 0:    # down: fall / drift down (no float)
        base = [DOWN] + [h for h in hor] + [NOP] + hor
    else:           # same row: walk
        base = hor + [NOP]
    return base or [NOP]


def follow_search(c, target, rmxy=None, guard=None, hold=3, levitate=False, log=None):
    """Goal-directed EFFICIENT executor: plan subgoal waypoints (levitation-aware
    BFS), then reach each with a small energy-scored micro-search (held bursts,
    cheapest route wins). Every input serves the next subgoal, and the least-
    effort way to reach it is chosen — deliberate, natural motion that still
    solves precise vertical maneuvers a deterministic pulse can't. Returns True
    on arrival at `target`."""
    rmxy = rmxy or room(c)
    grid = room_nav.load(*rmxy)
    def inroom(c_): return room(c_) == rmxy
    for _rep in range(4):
        if cell(c) == target:
            return True
        path = plan(grid, cell(c), target, levitate=levitate)
        if not path:
            return False
        progressed = False
        for (tc, tr) in path:
            if guard is not None and guard(c):
                return False
            cc, cr = cell(c)
            if (cc, cr) == (tc, tr):
                continue
            pool = _micro_pool(tc - cc, tr - cr)
            # On an up-move, A|UP pulses ARE the locomotion — don't penalize them;
            # only penalize reversals. Horizontal/down: penalize gratuitous jumps.
            cw = (0, 8) if tr < cr else (2, 8)
            hor_frames = 60 if tr < cr else 30
            def reached(c_, tc=tc, tr=tr):
                return cell(c_) == (tc, tr) or not inroom(c_)
            for seed in range(3):        # a few seeds for the precise foothold jumps
                m = c.mark()
                c.sample(reached, pool, rng_seed=(tc * 13 + tr + seed * 101), tries=300, horizon=hor_frames,
                         hold=hold, cost_weights=cw,
                         guard=(guard if guard is not None else (lambda c_: not inroom(c_))))
                if cell(c) == (tc, tr) or not inroom(c):
                    break
                c.rewind(m)
            if not inroom(c):
                return cell(c) == target
            if cell(c) == (tc, tr):
                progressed = True
            else:
                break          # micro-search stalled: re-plan from here
        if not progressed:
            break
    return cell(c) == target


def follow(c, target, rmxy=None, levitate=True, max_frames_per_cell=60, guard=None, log=None):
    """Deterministically drive `c` along the planned path to cell `target` in
    room `rmxy` (default current). Holds each committed action until the cell is
    reached (or it stalls), which reads as smooth, purposeful motion. Returns
    True on arrival."""
    rmxy = rmxy or room(c)
    grid = room_nav.load(*rmxy)
    path = plan(grid, cell(c), target, levitate=levitate)
    if not path:
        return False
    fcount = 0                                   # persistent pulse phase (keeps climb rhythm)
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
            c.do(_step_toward(c, tc, tr, levitate, fcount), 1)
            fcount += 1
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
            np_ = plan(grid, cell(c), target, levitate=levitate)
            if np_ is None:
                break
    return cell(c) == target
