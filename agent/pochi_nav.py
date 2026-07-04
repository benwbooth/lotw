"""Empirical movement navigator — the accurate Pochi movement model.

The static collision grid lies about Pochi: it can't express that A|UP is a
pulsed limited float, that a 1-wide shaft walls off LEFT/RIGHT, or that a jump
lands short. So instead of trusting a grid, we PROBE the real physics: from the
current state, simulate each primitive move in the emulator and see where Pochi
actually ends up. Then greedily take the move that best reduces distance to the
goal (with an anti-loop term and an effort/energy tie-break), and repeat.

Every move is a committed held burst that's been validated against the emulator,
so the motion is deliberate and always executable — no plan/reality mismatch.
"""
from __future__ import annotations

from composer import A, B, UP, DOWN, LEFT, RIGHT, NOP


def cell(c):
    s = c.state(); return (s["player_x_tile"], s["player_y"] // 16)


def room(c):
    r = c.ram(); return (r[0x47], r[0x48])


# Primitive moves as button sequences (frame granularity). Pochi's float is a
# 2-on/2-off A|UP pulse; walks are held; falls coast under gravity.
def _prims():
    up = [A | UP, A | UP, NOP, NOP]
    upl = [A | UP | LEFT, A | UP | LEFT, LEFT, LEFT]
    upr = [A | UP | RIGHT, A | UP | RIGHT, RIGHT, RIGHT]
    return {
        "L": [LEFT] * 20,           # long enough to cross a full cell from any edge
        "R": [RIGHT] * 20,
        "D": [DOWN] * 18,           # climb down a ladder / fall
        "F": [NOP] * 18,            # coast (let gravity fall off a ledge)
        "DL": [DOWN | LEFT] * 18,
        "DR": [DOWN | RIGHT] * 18,
        "CU": [UP] * 18,            # climb UP a ladder (plain UP; no-op off a ladder)
        "U": up * 6,                # levitate float (limited, needs footholds)
        "UL": upl * 6,
        "UR": upr * 6,
        # BLOCK-BREAKING: Pochi attacks (B) a blocking breakable block, then moves
        # into the opened space. Static grids mark these as solid walls, so without
        # this whole rooms read as impassable (this is what made the gloves pocket
        # look like an unescapable trap). No-op against permanent walls.
        "BL": [B | LEFT] * 6 + [LEFT] * 16,
        "BR": [B | RIGHT] * 6 + [RIGHT] * 16,
        "BU": [B | UP] * 8 + up * 4,
        "BD": [B | DOWN] * 6 + [DOWN] * 12,
    }


def probe(c, rmxy):
    """Simulate each primitive from the current state; return
    {name: (result_cell, result_room, input_bytes)}. Rewinds so `c` is unchanged."""
    start = c.mark()
    out = {}
    for name, seq in _prims().items():
        c.rewind(start)
        bs = bytearray()
        for a in seq:
            c.env.advance(a); bs.append(a)
            if room(c) != rmxy:      # left the room mid-move: stop here
                break
        out[name] = (cell(c), room(c), bytes(bs))
    c.rewind(start)
    return out


def navigate(c, target, rmxy=None, budget=80, guard=None, log=None):
    """Greedily drive `c` to cell `target` in room `rmxy` using empirically
    probed moves. Deliberate (committed bursts), efficient (distance + anti-loop
    + effort score), and executable (every move validated). Returns True on
    arrival."""
    rmxy = rmxy or room(c)

    def dist(cl):
        return abs(cl[0] - target[0]) + abs(cl[1] - target[1])

    visited = {}
    best_d = dist(cell(c))
    stale = 0
    for _ in range(budget):
        cl = cell(c)
        if cl == target:
            return True
        if guard is not None and guard(c):
            return False
        d = dist(cl)
        if d < best_d:
            best_d = d; stale = 0
        else:
            stale += 1
            if stale > 8:            # anti-thrash: stop flailing at a local minimum
                break
        visited[cl] = visited.get(cl, 0) + 1
        moves = probe(c, rmxy)
        best = None
        best_score = 1e18
        for nm, (ncl, nrm, bs) in moves.items():
            if nrm != rmxy or ncl == cl:
                continue                       # left room or didn't move: skip
            jumps = sum(1 for b in bs if b & 1)
            score = (dist(ncl)                 # progress toward goal
                     + 2.0 * visited.get(ncl, 0)   # anti-loop: avoid re-treading
                     + 0.01 * len(bs)              # prefer shorter moves
                     + 0.05 * jumps)               # prefer not jumping when equal
            if score < best_score:
                best, best_score = (nm, ncl, bs), score
        if best is None:
            break                                  # boxed in
        for b in best[2]:                          # commit the winning move
            c.env.advance(b); c.log.append(b)
        if log:
            log(f"  {best[0]} -> {best[1]}")
    return cell(c) == target


def explore(c, target, rmxy=None, budget=600, max_backtracks=60, guard=None, log=None):
    """Systematic empirical DFS to cell `target` — cracks DETOUR mazes that greedy
    can't (dead-ends that require moving AWAY from the goal, e.g. climb a ladder up
    and over). Probes real physics at each cell; visits goal-biased but BACKTRACKS
    on dead-ends (rewinding the log to a branch point). Committed, executable moves.
    Returns True on arrival. Costs a full-log replay per backtrack, so bounded."""
    rmxy = rmxy or room(c)

    def dist(cl):
        return abs(cl[0] - target[0]) + abs(cl[1] - target[1])

    visited = {cell(c)}
    # DFS stack: each entry = (mark_before_this_cell_moves, remaining_candidate_moves)
    stack = []
    steps = 0
    backtracks = 0
    while steps < budget and backtracks <= max_backtracks:
        cl = cell(c)
        if cl == target:
            return True
        if guard is not None and guard(c):
            return False
        # candidate moves from here: real, in-room, land on an UNVISITED cell,
        # ordered nearest-goal-first (goal-biased DFS)
        cands = []
        for nm, (ncl, nrm, bs) in probe(c, rmxy).items():
            if nrm == rmxy and ncl != cl and ncl not in visited:
                cands.append((dist(ncl), nm, ncl, bs))
        cands.sort()
        if cands:
            stack.append((c.mark(), cands[1:]))   # remember the alternatives here
            _, _, ncl, bs = cands[0]
            visited.add(ncl)
            for b in bs:
                c.env.advance(b); c.log.append(b)
            steps += 1
            if log: log(f"  -> {ncl}")
        else:
            # dead-end: backtrack to the most recent cell with an untried alternative
            while stack:
                mk, alts = stack.pop()
                # skip alternatives that got visited via another branch
                alts = [a for a in alts if a[2] not in visited]
                if alts:
                    c.rewind(mk); backtracks += 1
                    stack.append((mk, alts[1:]))
                    _, _, ncl, bs = alts[0]
                    visited.add(ncl)
                    for b in bs:
                        c.env.advance(b); c.log.append(b)
                    steps += 1
                    if log: log(f"  backtrack -> {ncl}")
                    break
            else:
                break   # exhausted
    return cell(c) == target


def bfs(c, target, rmxy=None, max_nodes=4000, log=None):
    """Empirical breadth-first search to cell `target` — GUARANTEED to find a
    (shortest, in cell-space) path if one exists, by exploring every reachable
    cell with real probed moves. Each frontier node stores an emulator SAVE-STATE
    (O(1) via the snapshot system), so expanding it is cheap; without snapshots
    this would be hopeless. Commits the winning move-sequence to the log. This is
    the tool that cracks detour mazes greedy/random can't."""
    import collections
    rmxy = rmxy or room(c)
    prims = _prims()
    start = c.env.save_state()
    q = collections.deque([(cell(c), start, [])])   # (cell, snapshot, [move_bytes...])
    seen = {cell(c)}
    found = None
    nodes = 0
    while q and nodes < max_nodes:
        cl, snap, path = q.popleft()
        nodes += 1
        if cl == target:
            found = path
            break
        for seq in prims.values():
            c.env.load_state(snap)
            bs = bytearray()
            for a in seq:
                c.env.advance(a); bs.append(a)
                if room(c) != rmxy:
                    break
            ncl = cell(c)
            if room(c) == rmxy and ncl != cl and ncl not in seen:
                seen.add(ncl)
                q.append((ncl, c.env.save_state(), path + [bytes(bs)]))
    c.env.load_state(start)                          # rewind emulator to the start
    if found is None:
        if log: log(f"  bfs: no path to {target} ({nodes} nodes, {len(seen)} cells)")
        return False
    for bs in found:                                 # commit the winning path
        for b in bs:
            c.env.advance(b); c.log.append(b)
    if log: log(f"  bfs: reached {target} in {len(found)} moves ({nodes} nodes)")
    return cell(c) == target


def cross_bfs(c, hint, nxt, entry_ok=None, targets=None, log=None):
    """Deterministic, entry-coupled room crossing — the fix for the recurring
    'lands Pochi in a stuck cell' problem. BFS (reliable, no RL variance) to each
    candidate exit cell, push across, and accept the crossing ONLY if `entry_ok`
    holds in the next room (e.g. the goal is reachable from where we land). Tries
    exit cells nearest-first; snapshots make the retries cheap. Returns True on a
    good crossing (Pochi in `nxt` with a navigable entry)."""
    import room_nav
    cur = room(c)
    g = room_nav.load(*cur)
    push = {"right": RIGHT, "left": LEFT, "down": DOWN, "up": A | UP}[hint]
    if targets is None:
        if hint in ("up", "down"):
            edge = 0 if hint == "up" else 11
            interior = 1 if hint == "up" else 10
            targets = [(cc, interior) for cc in range(64) if (g[edge][cc] & 0x3F) < 48]
        else:
            side = 0 if hint == "left" else 63
            interior = 2 if hint == "left" else 61
            targets = [(interior, rr) for rr in range(12) if (g[rr][side] & 0x3F) < 48]
    here = cell(c)
    for tgt in sorted(targets, key=lambda t: abs(t[0] - here[0]) + abs(t[1] - here[1])):
        m = c.mark()
        if bfs(c, tgt, rmxy=cur):
            c.macro(push, lambda c_: room(c_) != cur, 80)
            if room(c) == nxt and (entry_ok is None or entry_ok(c)):
                if log: log(f"  cross {cur}->{nxt} via exit {tgt}, entry {cell(c)}")
                return True
        c.rewind(m)
    return False


def cross(c, hint, nxt, targets=None, guard=None, log=None):
    """Cross to adjacent room `nxt` (direction `hint`): empirically navigate to a
    cell just inside the exit edge, then push across. `targets` overrides the
    candidate interior cells (e.g. force the col-61 gloves drop)."""
    import room_nav
    from composer import A, UP
    cur = room(c)
    g = room_nav.load(*cur)
    push = {"right": RIGHT, "left": LEFT, "down": DOWN, "up": A | UP}[hint]
    if targets is None:
        if hint in ("up", "down"):
            edge = 0 if hint == "up" else 11
            interior = 1 if hint == "up" else 10
            targets = [(cc, interior) for cc in range(64) if (g[edge][cc] & 0x3F) < 48]
        else:
            side = 0 if hint == "left" else 63
            interior = 2 if hint == "left" else 61
            targets = [(interior, rr) for rr in range(12) if (g[rr][side] & 0x3F) < 48]
    here = cell(c)
    def leftcur(c_): return room(c_) != cur or (guard(c_) if guard else False)
    for tgt in sorted(targets, key=lambda t: abs(t[0] - here[0]) + abs(t[1] - here[1])):
        m = c.mark()
        navigate_plan(c, tgt, rmxy=cur, guard=leftcur, log=log)
        if room(c) == cur and abs(cell(c)[0] - tgt[0]) + abs(cell(c)[1] - tgt[1]) <= 2:
            c.macro(push, lambda c_: room(c_) != cur, 80)
            if room(c) == nxt:
                # entry-coupling: only accept a landing Pochi can actually move from
                landed = cell(c)
                if any(ncl != landed for ncl, _nr, _bs in probe(c, nxt).values()):
                    return True
        c.rewind(m)
    return False


def navigate_plan(c, target, rmxy=None, guard=None, log=None):
    """Subgoal-guided empirical navigation: a static BFS plan supplies the
    detour-aware waypoints (so we don't get trapped in local minima), and the
    empirical greedy `navigate` covers the short, always-executable hop to each.
    Combines detour-aware planning with accurate, deliberate execution."""
    import room_nav
    import path_exec as PE
    rmxy = rmxy or room(c)
    grid = room_nav.load(*rmxy)
    for _rep in range(10):
        if cell(c) == target:
            return True
        path = PE.plan(grid, cell(c), target, levitate=False)
        if not path:
            return navigate(c, target, rmxy=rmxy, guard=guard, log=log)
        progressed = False
        for wp in path:
            if cell(c) == wp:
                continue
            navigate(c, wp, rmxy=rmxy, budget=22, guard=guard, log=log)
            if guard is not None and guard(c):
                return False
            if room(c) != rmxy:
                return cell(c) == target
            if cell(c) == wp:
                progressed = True
            else:
                break                # hop stalled: re-plan from where we are
        if not progressed:
            break
    return cell(c) == target
