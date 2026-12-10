"""Measure HOI4's map camera: put it through a fixed routine with our own input and record where it is.

The camera is found by its height, which the game clamps to NFrontend CAMERA_MAX_HEIGHT / CAMERA_MIN_HEIGHT
(3000 / 50): zoomed all the way out, every float that reads 3000.0; zoomed all the way in, the one of those that
reads 50.0. That float is the camera position's y; the position is (x, y, z) around it (map px, y up, z north)
and the point it looks at follows it (x, ground y, z). FOV etc. are read once from just before it.

The routine (deterministic: the same inputs every run, the game paused, the pointer placed by us):
  zoom_in     from the top, one wheel notch at a time down to the bottom (each notch left to settle)
  zoom_out    the same back up
  pan_*       at several heights: an arrow key held, the pointer at the screen's right edge, a middle-button drag
  cursor_zoom one notch in and out with the pointer off the screen's centre (zoom to the cursor or not?)

Writes OUT/camera.tsv (t s, phase, camera x y z, look-at x y z: every poll, ~1 ms apart) and OUT/camera.json
(the static values and the routine's parameters). Takes the screen for a few minutes; the game must be in a
running game (not the menu) with the HOI4 bridge loaded.

    python tools/camera_probe.py [--out recordings/camera_probe]
"""
import argparse
import json
import os
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "..", "hoi4-bridge", "client"))
from hoi4rec.memory import Process  # noqa: E402
from hoi4rec.gameinput import GameWindow  # noqa: E402
import hoi4bridge  # noqa: E402

MAX_H, MIN_H = 3000.0, 50.0
SETTLE = 1.6            # s after each notch / pan for the camera to come to rest
PAN_HEIGHTS = (60, 150, 400, 1000, 2500)


def find_camera(p, g):
    g.focus()
    g.point(0.5, 0.5)
    g.wheel(-80, gap=0.01)
    time.sleep(2.5)
    hits = list(p.search(struct.pack("<f", MAX_H), align=4))
    g.focus()
    g.point(0.5, 0.5)
    g.wheel(80, gap=0.01)
    time.sleep(2.5)
    keep = [a for a in hits if p.read(a, 4) == struct.pack("<f", MIN_H)]
    if len(keep) != 1:
        raise RuntimeError("camera height not found uniquely: %d candidates" % len(keep))
    return keep[0] - 4   # the position's x


class Poller(threading.Thread):
    """Reads the camera position and look-at point as fast as it can, with the current phase."""

    def __init__(self, p, pos):
        super().__init__(daemon=True)
        self.p, self.pos = p, pos
        self.phase = "start"
        self.rows = []
        self.stop = False
        self.t0 = time.perf_counter()

    def now(self):
        b = self.p.read(self.pos, 24)
        return struct.unpack("<6f", b)

    def run(self):
        last = None
        while not self.stop:
            v = self.now()
            if v != last:
                self.rows.append((time.perf_counter() - self.t0, self.phase) + v)
                last = v
            time.sleep(0.0005)


def go_to_height(g, poll, target):
    """Wheel to the notch nearest a height (from wherever the camera is)."""
    for _ in range(80):
        h = poll.now()[1]
        if abs(h - target) < 0.12 * target:
            return
        g.wheel(1 if h > target else -1)
        time.sleep(0.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "..", "recordings", "camera_probe"))
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    p = Process()
    g = GameWindow(p.pid)
    hoi4bridge.send("bridge.pause on")
    pos = find_camera(p, g)
    fov, aspect, near, far = struct.unpack("<4f", p.read(pos - 0xA4, 16))
    x, y, w, h = g.client_rect()
    meta = {"fov_rad": fov, "aspect": aspect, "near": near, "far": far, "screen": [w, h],
            "version": hoi4bridge.send("bridge.version")[0], "settle_s": SETTLE, "pan_heights": PAN_HEIGHTS}
    print(meta)

    poll = Poller(p, pos)
    poll.start()
    g.focus()
    g.point(0.5, 0.5)

    poll.phase = "zoom_out_full"
    g.wheel(-80, gap=0.01)
    time.sleep(2.5)
    for phase, step in (("zoom_in", 1), ("zoom_out", -1)):
        poll.phase = phase
        for _ in range(60):
            before = poll.now()[1]
            g.wheel(step)
            time.sleep(SETTLE)
            if poll.now()[1] == before:
                break           # at the end of the range

    for target in PAN_HEIGHTS:
        poll.phase = "seek"
        go_to_height(g, poll, target)
        time.sleep(SETTLE)
        tag = "%d" % round(poll.now()[1])
        poll.phase = "pan_key_right_" + tag
        g.hold("right", 1.0)
        time.sleep(SETTLE)
        poll.phase = "pan_key_up_" + tag
        g.hold("up", 1.0)
        time.sleep(SETTLE)
        poll.phase = "pan_edge_right_" + tag
        g.point(1.0, 0.5)
        time.sleep(1.0)
        g.point(0.5, 0.5)
        time.sleep(SETTLE)
        poll.phase = "pan_drag_" + tag
        g.drag("middle", (0.5, 0.5), (0.3, 0.5), 0.5)       # 0.2 of the screen width to the left
        time.sleep(SETTLE)

    poll.phase = "seek"
    go_to_height(g, poll, 400)
    time.sleep(SETTLE)
    poll.phase = "cursor_zoom_in"
    g.point(0.85, 0.25)
    g.wheel(1)
    time.sleep(SETTLE)
    poll.phase = "cursor_zoom_out"
    g.wheel(-1)
    time.sleep(SETTLE)
    g.point(0.5, 0.5)

    poll.stop = True
    poll.join()
    with open(os.path.join(a.out, "camera.tsv"), "w", encoding="utf-8") as f:
        f.write("t\tphase\tx\ty\tz\tlook_x\tlook_y\tlook_z\n")
        for r in poll.rows:
            f.write("%.5f\t%s\t" % r[:2] + "\t".join("%.4f" % v for v in r[2:]) + "\n")
    with open(os.path.join(a.out, "camera.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1)
    print(len(poll.rows), "rows ->", a.out)


if __name__ == "__main__":
    main()
