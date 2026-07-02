"""Route runner: executes a declarative leg plan against the composer.

The plan is a list of ops; each op is retried (executor first, search
fallback), and progress is dumped after every op so a run can always resume.

  ("hop",    x_px, y_px)          goto within the current room (learned executor)
  ("room",   (rx, ry), hint)      reach an adjacent room; hint = "down"/"left"/
                                  "right"/"up" biases the fallback search
  ("descend", col_px)             mount-and-ride a down-ladder at a column
  ("nop",    frames)              settle
  ("save",   name, note)          write fixtures/reference/<name>.replay

Usage:  python agent/route_runner.py <start.replay> <plan.py-literal-file>
        (or import run_plan from other scripts)
"""

from __future__ import annotations

import sys

sys.path.insert(0, "agent")
import numpy as np  # noqa: E402
import torch  # noqa: E402

from composer import (  # noqa: E402
    A, B, DOWN, LEFT, NOP, RIGHT, UP, Composer, objects,
)
from goto_executor import GotoExecutor  # noqa: E402
from room_graph import GRAPH, path as room_path  # noqa: E402

torch.set_num_threads(6)

DIR_ACTS = {
    # A|UP variants are the high-jump (char 4 / Lyll) — needed to clear up-exits
    # a plain walk/climb can't reach; harmless for climbers (A|UP ~ jump+up).
    "down":  [DOWN, DOWN | LEFT, DOWN | RIGHT, LEFT, RIGHT, A, UP, NOP],
    "up":    [A | UP, UP, A | UP | LEFT, A | UP | RIGHT, UP | LEFT, UP | RIGHT, A, LEFT, RIGHT, NOP],
    "left":  [LEFT, A | LEFT, UP, DOWN, A, NOP],
    "right": [RIGHT, A | RIGHT, UP, DOWN, A, NOP],
}


def guard(c):
    r = c.ram()
    return r[0x40] > 4 or r[0x48] == 16


def room(c):
    r = c.ram()
    return (r[0x47], r[0x48])


def px(c):
    s = c.state()
    return s["player_x_tile"] * 16 + s["player_x_fine"]


def _stabilize(c, ex, expected) -> bool:
    """After a transition, move to the room interior so the player doesn't fall
    back across the boundary it just entered. True if still in `expected` after."""
    ex.run(c, 512, 96, room=expected, tol=220, max_steps=90, guard=guard)
    return room(c) == expected


def _follow_path(c, ex, cur, waypoints) -> bool:
    """Drive the executor along the nav-BFS waypoints (subsampled) so the player
    traverses the room's interior (climbing/jumping) to reach the exit cell.
    Returns True if the player ends near the final waypoint's column."""
    if not waypoints:
        return False
    for wc, wr, _mv in waypoints[::3] + [waypoints[-1]]:
        if room(c) != cur:
            return True                         # already crossed en route
        ex.run(c, wc * 16 + 8, wr * 16 + 8, room=cur, tol=28, max_steps=140, guard=guard)
    s = c.state()
    return abs(s["player_x_tile"] - waypoints[-1][0]) <= 3


def nav_cross(c, hint, expected, target_key=None, ex=None, search=0) -> bool:
    """Cross using the intra-room BFS navigator (room_nav): find which opening is
    actually reachable from the player's spot over the ROM collision model, get
    there, push through. Reliable primary method (e.g. (1,5) exits DOWN via col
    62, not the walled-off col 1). target_key pins a SPECIFIC opening (from a
    plan_route leg). For up/down the opening is a COLUMN (walk_to_px + descend/
    climb); for left/right it's a ROW/height (drive the executor to the edge cell
    at that height, then push). `search`>0 adds a bounded search finisher: the
    navigator PROVED the exit is reachable, so after the fast methods position
    the player, search nails the precise crossing (e.g. ladder mounts)."""
    import room_nav
    cur = room(c)
    grid = room_nav.load(*cur)
    s = c.state()
    push = {"left": LEFT, "right": RIGHT, "up": UP, "down": DOWN}[hint]
    seed = 700 + hash((cur, hint)) % 1000
    if hint in ("up", "down"):
        path = room_nav.reach_exit(grid, s["player_x_tile"], s["player_y"] // 16, hint)
        if not path:
            return False
        in_room = [w for w in path if 0 <= w[1] < 12]
        exit_col = target_key if target_key is not None else (in_room[-1][0] if in_room else path[-1][0])
        # Simple case: straight walk to the exit column works (open floor).
        for nud in (0, 4, -4, 8, -8, 12, -12):
            m = c.mark()
            if c.walk_to_px(exit_col * 16 + 8 + nud, tol=2, max_frames=600) \
                    and c.macro(push, lambda c_: room(c_) != cur, 220) and room(c) == expected:
                return True
            c.rewind(m)
        # Complex room: FOLLOW the nav path (climb/jump/walk through the interior)
        # by driving the executor waypoint-to-waypoint, then push off the edge.
        if ex is not None and _follow_path(c, ex, cur, in_room) and \
                c.macro(push, lambda c_: room(c_) != cur, 220) and room(c) == expected:
            return True
        # Search finisher from the advanced position (path-follow leaves us close).
        if search:
            m = c.mark()
            if ex is not None:
                _follow_path(c, ex, cur, in_room)     # advance (no rewind)
            if room(c) == expected:
                return True
            if c.sample(lambda c_: room(c_) == expected, DIR_ACTS[hint],
                        rng_seed=seed, tries=search, horizon=320, guard=guard):
                return True
            c.rewind(m)
        return False
    # horizontal: exits are keyed by ROW; drive the executor to the edge cell at
    # that height (a within-room goto it's good at), then push off the edge.
    rows = room_nav.exit_columns(grid, s["player_x_tile"], s["player_y"] // 16, hint)
    if not rows:
        return False
    edge_x = 8 if hint == "left" else 1016
    order = [target_key] if target_key in rows else sorted(rows, key=lambda rr: rows[rr])
    for row in order:
        m = c.mark()
        if ex is not None:
            ex.run(c, edge_x, row * 16 + 8, room=cur, tol=36, max_steps=320, guard=guard)
        else:
            c.walk_to_px(edge_x, tol=2, max_frames=500)
        if c.macro(push, lambda c_: room(c_) != cur, 160) and room(c) == expected:
            return True
        c.rewind(m)
    return False


def cross(c, ex, hint, expected, i=0) -> bool:
    """Cross the current room's edge in `hint` direction, requiring arrival in
    the SPECIFIC `expected` room (else rewind + retry — never accept a wrong-way
    fall)."""
    cur = room(c)
    if nav_cross(c, hint, expected, ex=ex):  # reliable intra-room BFS first
        return True
    push = {"left": LEFT, "right": RIGHT, "up": UP, "down": DOWN}[hint]
    # For up/down, aim at the room's actual EDGE-OPENING columns (not the player's
    # current column — the exit may be at the far side of the room).
    open_cols = []
    if hint in ("up", "down"):
        from room_graph import _load
        g = _load(*cur)
        edge = 0 if hint == "up" else 11
        open_cols = [col for col in range(64) if g[edge][col] in (64, 192)]
    for attempt in range(8):
        m = c.mark()
        s = c.state()
        if hint in ("left", "right"):
            ex_x = 4 if hint == "left" else 1016
            ex_y = 96
        else:
            px = s["player_x_tile"]
            col = min(open_cols, key=lambda cc: abs(cc - px)) if open_cols else px
            if attempt >= 4 and open_cols:            # later attempts: try other openings
                col = open_cols[attempt % len(open_cols)]
            ex_x, ex_y = col * 16 + 8, (8 if hint == "up" else 180)
        ex.run(c, ex_x, ex_y, room=cur, tol=40, max_steps=320, guard=guard)
        c.macro(push, lambda c_: room(c_) != cur, 120)
        if room(c) == expected and _stabilize(c, ex, expected):
            return True
        c.rewind(m)
    # Ladder climb for up/down: the executor rarely nails a precise ladder ride,
    # so walk to each ladder column in the room and hold the direction.
    if hint in ("up", "down"):
        from room_graph import _load
        grid = _load(*cur)
        edge = 0 if hint == "up" else 11
        cols = [col for col in range(64) if grid[edge][col] in (64, 192)
                and grid[5][col] in (64, 192, 111)]           # ladder reaching that edge
        for col in cols:
            for nud in (0, 8, -8, 4, -4):
                m = c.mark()
                if not c.walk_to_px(col * 16 + 8 + nud, tol=2, max_frames=400):
                    c.rewind(m); continue
                if c.macro(push, lambda c_: room(c_) != cur, 300) and room(c) == expected and _stabilize(c, ex, expected):
                    return True
                c.rewind(m)
    if c.sample(lambda c_: room(c_) == expected,
                DIR_ACTS[hint], rng_seed=300 + i, tries=150, horizon=300, guard=guard):
        return _stabilize(c, ex, expected)
    return False


def run_plan(c: Composer, ex: GotoExecutor, plan, scratch="/tmp/ben/scratch/route_progress.bytes",
             log=print) -> bool:
    for i, op in enumerate(plan):
        kind = op[0]
        ok = False
        if kind == "hop":
            _, gx, gy = op
            for _ in range(3):
                m = c.mark()
                ex.run(c, gx, gy, room=room(c), tol=32, max_steps=300, guard=guard)
                d = ex.dist(c, ((gx, gy), room(c)))
                if d <= 48:
                    ok = True
                    break
                c.rewind(m)
            if not ok:  # search fallback toward the target
                tgt_room = room(c)
                ok = c.sample(
                    lambda c_: ex.dist(c_, ((gx, gy), tgt_room)) <= 48,
                    [RIGHT, LEFT, UP, DOWN, A, A | RIGHT, A | LEFT, B, NOP],
                    rng_seed=200 + i, tries=120, horizon=250, guard=guard)
        elif kind == "room":
            _, target, hint = op
            ok = cross(c, ex, hint, target, i)
        elif kind == "goto_room":
            # pathfind the ROM connectivity graph from here and execute each leg
            _, dst = op
            p = room_path(room(c), dst)
            if p is None:
                log(f"    no graph path {room(c)}->{dst}")
                ok = False
            else:
                log(f"    graph path: {[(r,d) for r,d in p]}")
                ok = True
                for src, d in p:
                    nxt = GRAPH[src][d]
                    if not cross(c, ex, d, nxt, i):
                        log(f"    stuck crossing {src}--{d}-->{nxt} (at {room(c)})")
                        ok = False
                        break
                    log(f"    crossed to {room(c)} (wanted {nxt})")
        elif kind == "descend":
            _, col = op
            start_room = room(c)
            for nudge in range(-6, 8, 2):
                m = c.mark()
                if not c.walk_to_px(col + nudge, tol=1, max_frames=400):
                    c.rewind(m)
                    continue
                y0 = c.state()["player_y"]
                if c.macro(DOWN, lambda c_: c_.state()["player_y"] > y0 + 8
                           or room(c_) != start_room, 60):
                    c.macro(DOWN, lambda c_: room(c_) != start_room, 400)
                    ok = room(c) != start_room
                    if ok:
                        break
                c.rewind(m)
        elif kind == "nop":
            c.do(NOP, op[1])
            ok = True
        elif kind == "save":
            _, name, note = op
            n = c.save(f"fixtures/reference/{name}.replay", note)
            log(f"  SAVE {name}.replay ({n}f)")
            ok = True
        s = c.state()
        log(f"op{i} {op[:2]}: {'ok' if ok else 'FAIL'} room={room(c)} "
            f"xy=({s['player_x_tile']},{s['player_y']}) hp={c.ram()[0x58]} log={len(c.log)}f")
        open(scratch, "wb").write(bytes(c.log))
        if not ok:
            return False
    return True


if __name__ == "__main__":
    from lotw_gym import load_replay
    c = Composer(prefix=load_replay(sys.argv[1]))
    ex = GotoExecutor(checkpoint="agent/runs/ppo_goto_hz.pt")
    plan = eval(open(sys.argv[2]).read())  # trusted local plan file
    print("plan:", len(plan), "ops; start:", room(c), c.state()["player_x_tile"])
    ok = run_plan(c, ex, plan)
    print("PLAN", "COMPLETE" if ok else "STOPPED")
