"""RL-beam navigator — adaptive movement + search-based aiming.

The core problem (diagnosed the hard way): the trained RL executor moves
ADAPTIVELY — it climbs ledges with feedback-driven jump/float timing that fixed
BFS primitives cannot reproduce — but it isn't precisely *aimable* (it drifts
"toward" a goal, not to it). Fixed-primitive BFS is the opposite: perfectly
aimable, but its canned moves can't climb.

The synthesis: a snapshot-forked BEAM SEARCH that uses the RL as its adaptive
step function. Each burst forks the current beam states (cheap, thanks to O(1)
save-states), runs the RL a few frames toward the goal from each (several
executors give sampling diversity), and keeps the beam of states closest to the
goal. The RL supplies the climbing; the beam supplies the aiming. The winning
byte-suffix is committed to the log (deterministic on replay).
"""
from __future__ import annotations

from goto_executor import GotoExecutor

_EXS = None


def _executors(n=8, checkpoint="agent/runs/ppo_goto_pochi.pt"):
    global _EXS
    if _EXS is None or len(_EXS) != n:
        _EXS = [GotoExecutor(checkpoint=checkpoint, seed=s) for s in range(n)]
    return _EXS


def rl_beam_nav(c, txp, typ, room, bursts=16, beam_w=6, burst_steps=8,
                tol=18, guard=None, checkpoint="agent/runs/ppo_goto_pochi.pt",
                log=None):
    """Drive composer `c` to world pixel (txp, typ) in `room`, committing the
    inputs to `c.log`. Beam search over RL bursts; returns True within `tol`."""
    exs = _executors(checkpoint=checkpoint)

    def dist():
        s = c.state()
        px = s["player_x_tile"] * 16 + s["player_x_fine"]
        return abs(px - txp) + abs(s["player_y"] - typ)

    base_len = len(c.log)
    snap0 = c.env.save_state()
    # beam entry = (dist, snapshot, suffix_bytes)
    beam = [(dist(), snap0, b"")]
    best = beam[0]
    for _ in range(bursts):
        if beam[0][0] <= tol:
            break
        cand = []
        for d0, snap, suf in beam:
            if d0 <= tol:
                cand.append((d0, snap, suf))
                continue
            for ex in exs:
                c.env.load_state(snap)
                ex.frames.clear()
                n0 = len(c.log)
                ex.run(c, txp, typ, room=room, tol=tol,
                       max_steps=burst_steps, guard=guard)
                rec = bytes(c.log[n0:])
                del c.log[n0:]                 # restore log for the next fork
                cand.append((dist(), c.env.save_state(), suf + rec))
        cand.sort(key=lambda t: t[0])
        # keep the closest, lightly deduped by resulting cell to spread the beam
        beam, seen = [], set()
        for d, snap, suf in cand:
            c.env.load_state(snap)
            s = c.state()
            key = (s["player_x_tile"], s["player_y"] // 16)
            if key in seen:
                continue
            seen.add(key)
            beam.append((d, snap, suf))
            if len(beam) >= beam_w:
                break
        if not beam:
            beam = cand[:beam_w]
        if beam[0][0] < best[0]:
            best = beam[0]
        if log:
            log(f"  burst best dist {beam[0][0]}")
    # commit the best suffix found
    c.env.load_state(snap0)
    del c.log[base_len:]
    for b in best[2]:
        c.env.advance(b)
        c.log.append(b)
    return dist() <= tol
