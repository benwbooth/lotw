"""Intra-room navigator: BFS over a room's cells using the ROM collision model.

Room adjacency (room_graph) tells us WHICH rooms connect; this tells us whether
a given spot inside a room can actually REACH an exit, and by what path. The
collision rule is from game.rs probe_player_solid_tile: metatile tile_id =
value & 0x3F; tile_id >= 48 (or == 2) is solid; value 64 is a ladder; everything
else is passable air (you fall through it). Cells are 16px; grid is 64 wide x 12
tall (rows 0..11), row-major to match the CSVs.

    from room_nav import load, reach_exit
    grid = load(x, y)
    plan = reach_exit(grid, start_col, start_row, "down")   # -> [(col,row,move),...] or None
"""

from __future__ import annotations

import collections
import csv

W, H = 64, 12
_CONSERVATIVE = [False]   # plan_route flips this so its legs are executable


def load(x, y):
    return [list(map(int, r)) for r in csv.reader(open(f"assets/rooms/room-{y:02d}-{x}.csv"))]


def solid(grid, c, r):
    if c < 0 or c >= W:
        return True          # side walls (horizontal exits handled separately)
    if r < 0 or r >= H:
        return False         # top/bottom are open (edge transitions)
    t = grid[r][c] & 0x3F
    return t >= 48 or t == 2


def ladder(grid, c, r):
    return 0 <= c < W and 0 <= r < H and grid[r][c] == 64


def on_ground(grid, c, r):
    """The player rests here if standing on solid/ladder, or clinging to a ladder."""
    return ladder(grid, c, r) or solid(grid, c, r + 1) or ladder(grid, c, r + 1)


def _settle(grid, c, r):
    """Apply gravity from (c,r): fall until resting. Returns final row (or H = fell
    out the bottom = a down-exit)."""
    while r < H and not on_ground(grid, c, r):
        r += 1
    return r


def neighbors(grid, c, r):
    """Yield (nc, nr, move) reachable in one action from resting cell (c,r)."""
    # climb
    if (ladder(grid, c, r) or ladder(grid, c, r + 1)) and not solid(grid, c, r - 1):
        yield c, r - 1, "up"
    if not solid(grid, c, r + 1):
        nr = _settle(grid, c, r + 1)
        yield c, nr, "down"
    # walk L/R (then settle by gravity)
    for dc, mv in ((-1, "left"), (1, "right")):
        nc = c + dc
        if not solid(grid, nc, r):
            yield nc, _settle(grid, nc, r), mv
    # jump: onto a ledge (A button). CONSERVATIVE mode (for plan_route, so legs
    # are actually executable) allows only well-supported 1-tile hops; the wider
    # model is for reachability queries where over-approximation is acceptable.
    drs = (1,) if _CONSERVATIVE[0] else (1, 2)
    dcs = (0, -1, 1) if _CONSERVATIVE[0] else (0, -1, 1, -2, 2)
    for dr in drs:
        if solid(grid, c, r - dr):
            break                       # ceiling: can't jump higher
        for dc in dcs:
            nc, nr = c + dc, r - dr
            if not solid(grid, nc, nr) and not solid(grid, c + (dc // 2 if dc else 0), r - dr):
                land = _settle(grid, nc, nr)
                if _CONSERVATIVE[0] and not (solid(grid, nc, land + 1) or ladder(grid, nc, land)):
                    continue            # conservative: land only on a real ledge
                if land != r or nc != c:            # actually moved/gained height
                    yield nc, land, "jump"


def reach_exit(grid, sc, sr, hint):
    """BFS from (sc,sr) to an exit in direction `hint`. Returns waypoint list
    [(col,row,move)...] ending at the exit, or None if unreachable."""
    sr = _settle(grid, sc, sr)
    # exit test
    if hint == "down":
        goal = lambda c, r: r >= H
    elif hint == "up":
        goal = lambda c, r: r < 0
    elif hint == "left":
        goal = lambda c, r: c <= 0
    else:
        goal = lambda c, r: c >= W - 1
    q = collections.deque([(sc, sr)])
    prev = {(sc, sr): None}
    while q:
        c, r = q.popleft()
        if goal(c, r):
            out = []
            cur = (c, r)
            while prev[cur] is not None:
                pc, mv = prev[cur]
                out.append((cur[0], cur[1], mv))
                cur = pc
            return out[::-1]
        if not (0 <= c < W and 0 <= r < H):
            continue                     # out-of-bounds cells are exits: terminal
        for nc, nr, mv in neighbors(grid, c, r):
            if (nc, nr) not in prev:
                prev[(nc, nr)] = ((c, r), mv)
                q.append((nc, nr))
    return None


def exit_columns(grid, sc, sr, hint):
    """All columns at which `hint` exit is reachable from (sc,sr), each with the
    path length (shorter = preferred). For down/up these are ladder columns you
    can actually get to; for left/right the row you leave at."""
    sr = _settle(grid, sc, sr)
    q = collections.deque([(sc, sr)])
    prev = {(sc, sr): None}
    outs = {}
    while q:
        c, r = q.popleft()
        term = (hint == "down" and r >= H) or (hint == "up" and r < 0) \
            or (hint == "left" and c <= 0) or (hint == "right" and c >= W - 1)
        if term:
            key = c if hint in ("down", "up") else r
            d = 0
            cur = (c, r)
            while prev[cur] is not None:
                cur = prev[cur][0]
                d += 1
            outs[key] = min(outs.get(key, 1e9), d)
            continue
        if not (0 <= c < W and 0 <= r < H):
            continue
        for nc, nr, mv in neighbors(grid, c, r):
            if (nc, nr) not in prev:
                prev[(nc, nr)] = ((c, r), mv)
                q.append((nc, nr))
    return outs


def reachable_cells(grid, sc, sr):
    sr = _settle(grid, sc, sr)
    seen = {(sc, sr)}
    q = collections.deque([(sc, sr)])
    while q:
        c, r = q.popleft()
        for nc, nr, _ in neighbors(grid, c, r):
            if 0 <= nr < H and (nc, nr) not in seen:
                seen.add((nc, nr))
                q.append((nc, nr))
    return seen


def plan_route(start_room, start_cell, goal_room, conservative=True):
    """BFS over (room, entry_cell) states — edges are exits actually REACHABLE
    from the entry cell (via exit_columns), landing at the mapped entry cell in
    the next room. Never routes into a trapped pocket. Returns legs
    [(room, hint, exit_key), ...] ending in goal_room, or None.
    conservative=False allows the wider 2-tile jump model (the executor can
    often do those) — use when the conservative plan finds no route."""
    from room_graph import GRAPH
    _CONSERVATIVE[0] = conservative
    try:
        start = (start_room, start_cell)
        q = collections.deque([start])
        prev = {start: None}
        while q:
            rm, cell = q.popleft()
            if rm == goal_room:
                legs = []
                cur = (rm, cell)
                while prev[cur] is not None:
                    pcur, hint, key = prev[cur]
                    legs.append((pcur[0], hint, key))
                    cur = pcur
                return legs[::-1]
            grid = load(*rm)
            for hint, nxt in GRAPH.get(rm, {}).items():
                for key in exit_columns(grid, cell[0], cell[1], hint):
                    if hint == "down":
                        ncell = (key, 0)
                    elif hint == "up":
                        ncell = (key, H - 1)
                    elif hint == "left":
                        ncell = (W - 1, key)
                    else:
                        ncell = (0, key)
                    st = (nxt, ncell)
                    if st not in prev:
                        prev[st] = ((rm, cell), hint, key)
                        q.append(st)
        return None
    finally:
        _CONSERVATIVE[0] = False


if __name__ == "__main__":
    import sys
    if sys.argv[1] == "plan":
        sr = tuple(int(v) for v in sys.argv[2].split(","))
        sc = tuple(int(v) for v in sys.argv[3].split(","))
        gr = tuple(int(v) for v in sys.argv[4].split(","))
        legs = plan_route(sr, sc, gr)
        print(f"plan {sr}@{sc} -> {gr}:")
        if legs is None:
            print("  NO REACHABLE ROUTE")
        else:
            for rm, h, k in legs:
                print(f"  {rm} --{h} (col/row {k})-->")
        sys.exit(0)
    x, y, sc, sr = (int(v) for v in sys.argv[1:5])
    grid = load(x, y)
    for hint in ("down", "up", "left", "right"):
        p = reach_exit(grid, sc, sr, hint)
        print(f"({x},{y}) from ({sc},{sr}) exit {hint}: "
              + (f"{len(p)} steps, cols {[w[0] for w in p]}" if p else "UNREACHABLE"))
