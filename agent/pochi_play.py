"""Reusable Pochi playthrough primitives: route room-to-room and open chests,
driven by the Pochi-capable goto policy + room_nav, with a step-checkpoint
harness for robustness. The brain (this module) authors precise steps; the
local model does the dumb A->B hops. See STRATEGY.md / memory for the method."""
from __future__ import annotations
import collections, sys
sys.path.insert(0, "agent")
from composer import Composer, A, B, UP, DOWN, LEFT, RIGHT, NOP, objects  # noqa: E402
from goto_executor import GotoExecutor  # noqa: E402
import room_nav  # noqa: E402
from room_graph import GRAPH, path as room_path  # noqa: E402

def cell(c): s = c.state(); return (s["player_x_tile"], s["player_y"] // 16)
def room(c): r = c.ram(); return (r[0x47], r[0x48])
def keys(c): return c.ram()[0x5b]
def invsum(c): return sum(c.ram()[0x60 + i] for i in range(16))
def invd(c): r = c.ram(); return {i: r[0x60 + i] for i in range(16) if r[0x60 + i]}

def _path_to(g, s, t):
    q = collections.deque([s]); prev = {s: None}
    while q:
        cu = q.popleft()
        if cu == t:
            out = []; x = cu
            while prev[x] is not None: out.append(x); x = prev[x]
            return out[::-1]
        for nc, nr, _ in room_nav.neighbors(g, *cu):
            if 0 <= nr < 12 and (nc, nr) not in prev: prev[(nc, nr)] = cu; q.append((nc, nr))
    return None

def nav_cell(ex, c, rmxy, targets):
    """Per-hop follow a BFS path to any of `targets` in room `rmxy` (local model
    hops + direction-aware recovery: DOWN to descend, A|UP to float up, A|hor to
    jump a gap). Returns final cell."""
    g = room_nav.load(*rmxy)
    def gd(c_): return c_.ram()[0x40] != 4 or (c_.ram()[0x47], c_.ram()[0x48]) != rmxy
    path = None
    for t in targets:
        path = _path_to(g, cell(c), t)
        if path: break
    if not path: return cell(c)
    # subsample waypoints (the executor covers ground between them) for speed
    wps = path[::2] + ([path[-1]] if path and path[-1] not in path[::2] else [])
    for (wc, wr) in wps:
        if room(c) != rmxy: break
        for k in range(2):
            m = c.mark(); ex.run(c, wc * 16 + 8, wr * 16 + 8, room=rmxy, tol=16, max_steps=70, guard=gd); cp = cell(c)
            if room(c) != rmxy or (abs(cp[0] - wc) <= 2 and abs(cp[1] - wr) <= 2): break
            hor = RIGHT if wc > cp[0] else (LEFT if wc < cp[0] else 0)
            rec = (DOWN | hor) if wr > cp[1] else (A | UP | hor if wr < cp[1] else A | hor)
            c.macro(rec, lambda c_: (cell(c_)[0] == wc and abs(cell(c_)[1] - wr) <= 1) or gd(c_), 24)
            if abs(cell(c)[0] - wc) <= 2 and abs(cell(c)[1] - wr) <= 2: break
            c.rewind(m)
    return cell(c)

def cross(ex, c, hint, target, exit_cells=None):
    """Cross to adjacent `target` room. exit_cells = candidate edge cells to aim
    at (default: the room's opening cells for this hint)."""
    cur = room(c)
    g = room_nav.load(*cur)
    if exit_cells is None:
        edge = {"up": 0, "down": 11}.get(hint)
        if edge is not None:
            cols = [cc for cc in range(64) if (g[edge][cc] & 0x3F) < 48]
            exit_cells = [(cc, edge) for cc in cols]
        else:
            rows = [rr for rr in range(12) if (g[rr][0 if hint == "left" else 63] & 0x3F) < 48]
            ec = 1 if hint == "left" else 62
            exit_cells = [(ec, rr) for rr in rows]
    def gd(c_): return c_.ram()[0x40] != 4 or c_.ram()[0x48] == 16
    push = {"left": LEFT, "right": RIGHT, "up": A | UP, "down": DOWN}[hint]
    # sort exit cells nearest-first so nav_cell picks a short path
    px = cell(c)[0]
    exit_cells = sorted(exit_cells, key=lambda t: abs(t[0] - px))
    for _ in range(3):
        m = c.mark()
        nav_cell(ex, c, cur, exit_cells)
        if room(c) == cur:              # at/near the edge -> push across
            c.macro(push, lambda c_: (c_.ram()[0x47], c_.ram()[0x48]) != cur, 100)
            if room(c) == cur:
                c.sample(lambda c_: (c_.ram()[0x47], c_.ram()[0x48]) == target,
                         [push, DOWN, RIGHT, LEFT, A | UP, NOP],
                         rng_seed=_ + hash((cur, hint)) % 500, tries=100, horizon=150, guard=gd)
        if room(c) == target: return True
        c.rewind(m)
    return False

def route(ex, c, legs, log=print):
    """Execute a room_path leg list [(room,hint),...] with step-checkpoint retries."""
    state = bytes(c.log)
    for (rmxy, hint) in legs:
        tgt = GRAPH[rmxy][hint]
        ok = False
        for r in range(4):
            cc = Composer(prefix=state)
            if room(cc) != rmxy: break
            if cross(ex, cc, hint, tgt):
                state = bytes(cc.log); ok = True
                log(f"  route {rmxy} --{hint}--> {tgt} (retry {r})"); break
        if not ok:
            log(f"  route STUCK {rmxy} --{hint}--> {tgt}")
            c.log[:] = bytearray(state); c.env.reset_replay(state); return False
    c.log[:] = bytearray(state); c.env.reset_replay(state); return True

def _exit_cells(hint, key):
    if hint == "up": return [(key, 0)]
    if hint == "down": return [(key, 11)]
    if hint == "left": return [(1, key), (0, key)]
    return [(62, key), (63, key)]

def route_to_room(ex, c, goal_room, checkpoint=None, log=print):
    """Entry-aware routing: re-plan (aggressive jumps) from the ACTUAL cell after
    each leg (execution drifts), cross to the planned exit cell, checkpoint. This
    respects intra-room reachability (never routes into a walled pocket)."""
    state = bytes(c.log)
    for _ in range(40):
        cc = Composer(prefix=state)
        if room(cc) == goal_room:
            c.log[:] = bytearray(state); c.env.reset_replay(state); return True
        legs = room_nav.plan_route(room(cc), cell(cc), goal_room, conservative=False)
        if not legs:
            log(f"  no plan from {room(cc)}@{cell(cc)} to {goal_room}"); break
        rmxy, hint, key = legs[0]
        tgt = GRAPH[rmxy][hint]
        ok = False
        for r in range(4):
            cc = Composer(prefix=state)
            if cross(ex, cc, hint, tgt, exit_cells=_exit_cells(hint, key)):
                state = bytes(cc.log); ok = True
                log(f"  {rmxy}@{cell(Composer(prefix=state))} <- {hint}->{tgt} (retry {r})")
                if checkpoint: open(checkpoint, "wb").write(state)
                break
        if not ok:
            log(f"  STUCK {rmxy} --{hint}--> {tgt}"); break
    c.log[:] = bytearray(state); c.env.reset_replay(state); return room(Composer(prefix=state)) == goal_room

def open_chest(ex, c, need_key=True, log=print, hold=3):
    """In the current room, find the $e9 locked chest, get a key if needed, nav to
    it, open it. Returns True if an inventory item was gained. hold>1 makes the
    key-hunt/open searches commit to actions in bursts (natural, less twitchy)."""
    rmxy = room(c)
    ch = [o for o in objects(c) if o["tile"] == 0xe9]
    if not ch:
        log("  no chest object in room"); return False
    ccol, crow = ch[0]["x_tile"], ch[0]["y_px"] // 16
    log(f"  chest at ({ccol},{crow})")
    def gd(c_): return c_.ram()[0x40] != 4 or (c_.ram()[0x47], c_.ram()[0x48]) != rmxy
    state = bytes(c.log)
    # descend off any top-edge perch first, so the key-hunt & open act from inside
    # the room (a top-edge float-up would eject to the room above).
    cc0 = Composer(prefix=state)
    cc0.macro(DOWN, lambda c_: c_.state()["player_y"] // 16 >= 1 or gd(c_), 40)
    if room(cc0) == rmxy: state = bytes(cc0.log)
    if need_key and keys(Composer(prefix=state)) < 1:
        for r in range(6):
            cc = Composer(prefix=state)
            # roam-and-attack: B to hit enemies (they drop keys when you hold <2),
            # movement to find them; DOWN to descend, A|UP to float up to any level.
            cc.sample(lambda c_: keys(c_) >= 1,
                      [B, B|LEFT, B|RIGHT, B|UP, B|DOWN, LEFT, RIGHT, DOWN, DOWN|LEFT, DOWN|RIGHT, A|UP, NOP],
                      rng_seed=r, tries=450, horizon=300, guard=gd, hold=hold)
            if keys(cc) >= 1: state = bytes(cc.log); log(f"  got key (retry {r})"); break
        else:
            log("  couldn't get a key"); return False
    i0 = invsum(Composer(prefix=state))
    for r in range(8):
        cc = Composer(prefix=state)
        # 1. descend off any top-edge perch (else float-up ejects to the room above)
        cc.macro(DOWN, lambda c_: c_.state()["player_y"] // 16 >= 1 or gd(c_), 40)
        # 2. nav (BFS + executor) to a reachable cell near the chest. room_nav's
        #    reachable set (jump model) finds the access cell even when a naive
        #    walk-left would hit walls; levitation then bridges the last gap.
        g = room_nav.load(*rmxy); rc = room_nav.reachable_cells(g, *cell(cc))
        near = sorted([(x, y) for x, y in rc if abs(x - ccol) <= 4 and abs(y - crow) <= 5],
                      key=lambda t: abs(t[0] - ccol) + abs(t[1] - crow))
        if near: nav_cell(ex, cc, rmxy, near[:5])
        # 3. levitation-aware open: A|UP floats up to chests ABOVE (Pochi levitates,
        #    which room_nav's jump model under-counts); also down/side/break. The
        #    in-room guard rewinds any float-out to the neighbouring room.
        if room(cc) == rmxy:
            cc.sample(lambda c_: invsum(c_) > i0,
                      [A|UP, A|UP|LEFT, A|UP|RIGHT, LEFT, RIGHT, DOWN, DOWN|LEFT, B, B|LEFT, B|RIGHT, NOP],
                      rng_seed=r, tries=800, horizon=220, guard=gd, hold=hold)
        if invsum(cc) > i0:
            c.log[:] = bytearray(cc.log); c.env.reset_replay(bytes(cc.log)); return True
    return False
