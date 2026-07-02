"""Extract a walkthrough's room-by-room route in OUR room coordinates.

The ROM gives us a perfect map (assettool render -> per-room PNGs); the video
gives us the ROUTE. This matches each sampled video frame to the room it shows
by per-tile mean-color correlation (robust to YouTube compression, sprites, and
sub-pixel scaling where pixel/edge template matching fails), sliding the 16-tile
screen window across each 64-tile room. Output: video-time -> (room, confidence).

Setup:
    cargo run --release --features assets --bin assettool -- render rom/lotw.nes assets RENDERDIR
    nix run nixpkgs#ffmpeg -- -i clip.mp4 -vf fps=1/3 frames/f%03d.png
    python agent/video_route.py RENDERDIR frames/ [base_seconds] [crop=y0,y1,x0,x1]

The crop is the game play-area within the (letterboxed) video frame; default is
tuned for a 854x480 UCBVG capture (HUD dropped). Verify with one frame first.
"""

from __future__ import annotations

import glob
import sys

import cv2
import numpy as np


def load_rooms(render_dir):
    rooms = {}
    for f in sorted(glob.glob(f"{render_dir}/room-*.png")):
        yy, x = f.split("room-")[1].split(".")[0].split("-")
        R = cv2.resize(cv2.imread(f), (1024, 192), interpolation=cv2.INTER_AREA)
        rooms[(int(x), int(yy))] = cv2.resize(R, (64, 12), interpolation=cv2.INTER_AREA).astype(np.float32)
    return rooms


def match(vf, rooms, crop):
    y0, y1, x0, x1 = crop
    play = cv2.resize(vf[y0:y1, x0:x1], (256, 192))
    V = cv2.resize(play, (16, 12), interpolation=cv2.INTER_AREA).astype(np.float32)
    a = (V - V.mean()).ravel(); na = np.linalg.norm(a) + 1e-6
    best = (-9.0, None, 0)
    for rm, R in rooms.items():
        for x in range(0, 49):
            w = R[:, x:x + 16, :]; b = (w - w.mean()).ravel()
            c = float((a * b).sum() / (na * np.linalg.norm(b) + 1e-6))
            if c > best[0]:
                best = (c, rm, x)
    return best  # (score, room, x_tile_offset)


def extract(render_dir, frames_dir, base=0, step=3, crop=(68, 470, 145, 712), conf=0.45):
    rooms = load_rooms(render_dir)
    route = []
    for f in sorted(glob.glob(f"{frames_dir}/*.png")):
        n = int("".join(ch for ch in f.split("/")[-1] if ch.isdigit()))
        t = base + (n - 1) * step
        sc, rm, xoff = match(cv2.imread(f), rooms, crop)
        rm = rm if sc >= conf else None
        if not route or route[-1][1] != rm:
            route.append([f"{t // 60}:{t % 60:02d}", rm, round(sc, 2), xoff])
    return route


if __name__ == "__main__":
    render_dir, frames_dir = sys.argv[1], sys.argv[2]
    base = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    crop = tuple(int(v) for v in sys.argv[4].split(",")) if len(sys.argv) > 4 else (68, 470, 145, 712)
    for tag, rm, sc, xoff in extract(render_dir, frames_dir, base, crop=crop):
        print(f"{tag}  room={rm}  conf={sc}  x_tile~{xoff}")
