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
    for (wc, wr) in path:
        if room(c) != rmxy: break
        for k in range(4):
            m = c.mark(); ex.run(c, wc * 16 + 8, wr * 16 + 8, room=rmxy, tol=13, max_steps=90, guard=gd); cp = cell(c)
            if room(c) != rmxy or (abs(cp[0] - wc) <= 1 and abs(cp[1] - wr) <= 1): break
            hor = RIGHT if wc > cp[0] else (LEFT if wc < cp[0] else 0)
            rec = (DOWN | hor) if wr > cp[1] else (A | UP | hor if wr < cp[1] else A | hor)
            c.macro(rec, lambda c_: (cell(c_)[0] == wc and abs(cell(c_)[1] - wr) <= 1) or gd(c_), 26)
            if abs(cell(c)[0] - wc) <= 1 and abs(cell(c)[1] - wr) <= 1: break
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
    for _ in range(6):
        m = c.mark()
        nav_cell(ex, c, cur, exit_cells)
        if room(c) == cur:
            c.sample(lambda c_: (c_.ram()[0x47], c_.ram()[0x48]) == target,
                     [push, push | (RIGHT if hint in ("up","down") else 0), DOWN, RIGHT, LEFT, NOP],
                     rng_seed=_ + hash((cur, hint)) % 500, tries=200, horizon=170, guard=gd)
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

def open_chest(ex, c, need_key=True, log=print):
    """In the current room, find the $e9 locked chest, get a key if needed, nav to
    it, open it. Returns True if an inventory item was gained."""
    rmxy = room(c)
    ch = [o for o in objects(c) if o["tile"] == 0xe9]
    if not ch:
        log("  no chest object in room"); return False
    ccol, crow = ch[0]["x_tile"], ch[0]["y_px"] // 16
    log(f"  chest at ({ccol},{crow})")
    def gd(c_): return c_.ram()[0x40] != 4 or (c_.ram()[0x47], c_.ram()[0x48]) != rmxy
    state = bytes(c.log)
    if need_key and keys(Composer(prefix=state)) < 1:
        for r in range(5):
            cc = Composer(prefix=state)
            cc.sample(lambda c_: keys(c_) >= 1, [B, B|LEFT, B|RIGHT, B|UP, B|DOWN, LEFT, RIGHT, UP, DOWN, NOP],
                      rng_seed=r, tries=350, horizon=260, guard=gd)
            if keys(cc) >= 1: state = bytes(cc.log); log(f"  got key (retry {r})"); break
        else:
            log("  couldn't get a key"); return False
    i0 = invsum(Composer(prefix=state))
    for r in range(6):
        cc = Composer(prefix=state)
        nav_cell(ex, cc, rmxy, [(ccol-1,crow),(ccol,crow),(ccol,crow+1),(ccol+1,crow),(ccol-2,crow)])
        if abs(cell(cc)[0]-ccol) <= 4:
            cc.sample(lambda c_: invsum(c_) > i0, [RIGHT, LEFT, UP, A|UP, RIGHT|A, LEFT|A, B, DOWN, NOP],
                      rng_seed=30+r, tries=250, horizon=150, guard=gd)
        if invsum(cc) > i0:
            c.log[:] = bytearray(cc.log); c.env.reset_replay(bytes(cc.log)); return True
    return False
