"""Room connectivity graph from the ROM room grids — the CORRECT adjacency.

The video gives room ORDER (noisy); this gives which rooms actually connect and
by which edge (up/down/left/right), from the metatile openings at each edge.
Transition rules mirror game.rs handle_player_room_transition: row 16 is the
non-scrolling hub (special warps); world grid is 4 wide (x 0..3) x 16 tall.

    from room_graph import GRAPH, path
    path((1,5),(0,6))  -> [((1,5),'up'), ((1,4),'left'), ...]  or None
"""

from __future__ import annotations

import collections
import csv
import glob

OPEN = {64, 192, 111}  # (legacy) ladder / vertical shaft / air


def _passable(v):
    """Matches room_nav's collision model: solid iff tile_id (low 6 bits) >= 48
    or == 2 (locked). Everything else is a passable edge cell."""
    t = v & 0x3F
    return t < 48 and t != 2


def _load(x, y):
    return [list(map(int, r)) for r in csv.reader(open(f"assets/rooms/room-{y:02d}-{x}.csv"))]


def _build():
    grid = {}
    for f in glob.glob("assets/rooms/room-*.csv"):
        y, x = (int(v) for v in f.split("room-")[1].split(".")[0].split("-"))
        grid[(x, y)] = _load(x, y)
    g = collections.defaultdict(dict)
    for (x, y), r in grid.items():
        left = any(_passable(r[row][0]) for row in range(12))
        right = any(_passable(r[row][63]) for row in range(12))
        top = any(_passable(r[0][c]) for c in range(64))
        bot = any(_passable(r[11][c]) for c in range(64))
        # horizontal (not the hub row 16)
        if y != 16:
            if x > 0 and left:
                g[(x, y)]["left"] = (x - 1, y)
            if x < 3 and right:
                g[(x, y)]["right"] = (x + 1, y)
            # vertical
            if top and y not in (0, 16):
                g[(x, y)]["up"] = (x, y - 1)
            if bot and y < 15:
                g[(x, y)]["down"] = (x, y + 1)
    return dict(g)


GRAPH = _build()


def path(src, dst):
    """BFS shortest edge-path src->dst as [(room, dir), ...] ending AT dst."""
    if src == dst:
        return []
    q = collections.deque([src])
    prev = {src: None}
    while q:
        u = q.popleft()
        for d, v in GRAPH.get(u, {}).items():
            if v not in prev:
                prev[v] = (u, d)
                if v == dst:
                    out = []
                    cur = v
                    while prev[cur] is not None:
                        pu, pd = prev[cur]
                        out.append((pu, pd))
                        cur = pu
                    return out[::-1]
                q.append(v)
    return None


if __name__ == "__main__":
    import sys
    a = tuple(int(v) for v in sys.argv[1].split(","))
    b = tuple(int(v) for v in sys.argv[2].split(","))
    print(f"exits per room touched:")
    p = path(a, b)
    if p is None:
        print(f"NO PATH {a}->{b}")
    else:
        print(f"path {a}->{b}: " + " ".join(f"{r}--{d}-->" for r, d in p) + f" {b}")
