"""Measure when HOI4 shows victory point icons and names: centre the camera on a victory point, step the camera
height from low to high, and keep a screen crop around it at every step.

The camera is moved by writing it (the target and the drawn copy, so the view is there at once; see
camera_probe.py for how it is found), always looking straight at the victory point from the game's fixed 30 px
back offset, so the icon stays at the screen's centre and only the height changes. The victory point's spot is
its province's map/unitstacks.txt type 38 entry (type 0 when it has none).

Writes OUT/vp_probe.json (screen, FOV, each province's victory points, spot and the heights) and OUT/PROV.npz
(heights, crops: one RGB crop per height, CROP px around the screen centre). The analysis (when the dot and the
name go) is hoi4-remade's Tools/prototypes/victory_points/vp_cutoffs.py.

The game must be in a running game (not the menu), unpaused windows closed, with the bridge loaded. Takes the
screen for a few minutes.

    python tools/vp_probe.py [--out recordings/vp_probe] [--camera ADDR] [--provinces 6521,692,...]
                             [--offset FX,FY]
--camera: the camera's address from an earlier run in the same game session (skips the wheel search).
--offset: put the victory point off the screen's centre, at this fraction of the screen (0.5,0.5 = centre), to
see whether the cut-off is the camera's height or its distance to the icon.
"""
import argparse
import ctypes
import json
import os
import struct
import sys
import time

import numpy as np
from PIL import ImageGrab

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "hoi4-bridge", "client"))
from hoi4rec.memory import Process  # noqa: E402
from hoi4rec.gameinput import GameWindow  # noqa: E402
from hoi4rec.gamefiles import GameFiles  # noqa: E402
from hoi4rec import mapdata  # noqa: E402
import hoi4bridge  # noqa: E402
from camera_probe import find_camera  # noqa: E402

# 1936 Europe: Germany's own (the player's: green) at each value it has, other countries' (grey) for the values
# Germany lacks, and capitals (stars).
DEFAULT = [11435, 6298, 6421, 9557, 9575, 6375, 11531, 587, 6469, 11544, 692, 9517, 6521,
           351, 512, 4076, 3414, 3673, 6598, 3544, 391, 11542, 11666, 11506]
BACK = 30.0           # the camera stands this far south of the point it looks at (camera_probe)
GROUND = 9.5          # the look-at point's height
CROP = (-60, -50, 260, 50)   # px around the screen centre: left, top, right, bottom
SETTLE = 0.08         # s for the frame to show a new camera once the game draws from it

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenProcess.restype = ctypes.c_void_p
k32.WriteProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t,
                                   ctypes.c_void_p]


class Camera:
    """Writes the camera: the target position and look-at at POS, the drawn copy 24 bytes before."""

    def __init__(self, p, pos):
        self.p, self.pos = p, pos
        self.h = k32.OpenProcess(0x0438, False, p.pid)   # VM_OPERATION | VM_READ | VM_WRITE | QUERY_INFORMATION
        if not self.h:
            raise RuntimeError("cannot open the game for writing (error %d)" % ctypes.get_last_error())
        self.fov = struct.unpack("<f", p.read(pos - 0xA4, 4))[0]

    def _write(self, addr, vals):
        b = struct.pack("<%df" % len(vals), *vals)
        if not k32.WriteProcessMemory(self.h, addr, b, len(b), None):
            raise RuntimeError("camera write failed (error %d)" % ctypes.get_last_error())

    def read(self):
        return struct.unpack("<6f", self.p.read(self.pos, 24))

    def shown_height(self):
        """The height the frame is drawn from (the copy the game works out from the drawn camera)."""
        return struct.unpack("<f", self.p.read(self.pos - 32, 4))[0]

    def put(self, look_x, look_z, height):
        """The target there, the drawn camera a hair above it: the game then eases the last bit, which is what
        makes it redraw (a drawn camera written equal to the target is never redrawn from)."""
        self._write(self.pos, (look_x, height, look_z - BACK, look_x, GROUND, look_z))
        h = height * 1.003
        self._write(self.pos - 24, (look_x, h, look_z - BACK, look_x, GROUND, look_z))

    def settle(self, height, timeout=2.0):
        t = time.perf_counter() + timeout
        while abs(self.shown_height() - height) > 0.005 * height:
            if time.perf_counter() > t:
                raise RuntimeError("the view did not follow the camera (shown %.2f, wanted %.2f)"
                                   % (self.shown_height(), height))
            time.sleep(0.01)
        time.sleep(SETTLE)

    def offset_look(self, x, z, height, fx, fy, screen):
        """The look-at point that puts map point (x, z) at screen fraction (fx, fy) from this height (flat ground,
        pinhole camera)."""
        if (fx, fy) == (0.5, 0.5):
            return x, z
        w, h = screen
        tan = np.tan(self.fov / 2)
        dy = height - GROUND
        pitch = np.arctan2(dy, BACK)                     # below the horizontal
        # the screen point's ray, in camera space (x right, y up, z forward), then to the world
        sx = (2 * fx - 1) * tan * w / h
        sy = (1 - 2 * fy) * tan
        fwd = np.array([0.0, -np.sin(pitch), np.cos(pitch)])
        up = np.array([0.0, np.cos(pitch), np.sin(pitch)])
        ray = fwd + sx * np.array([1.0, 0.0, 0.0]) + sy * up
        t = dy / -ray[1]
        hit_x, hit_z = ray[0] * t, ray[2] * t - BACK      # relative to the look-at point
        return x - hit_x, z - hit_z


def spots(files):
    """Province -> (x, z) of its victory point spot (unitstacks type 38, else 0)."""
    best = {}
    with open(files.find("map/unitstacks.txt"), encoding="utf-8-sig") as f:
        for line in f:
            parts = line.strip().split(";")
            if len(parts) < 5:
                continue
            prov, kind = int(parts[0]), int(parts[1])
            if kind in (0, 38) and (prov not in best or kind == 38):
                best[prov] = (float(parts[2]), float(parts[4]), kind)
    return best


def heights():
    h, out = 55.0, []
    while h < 1400:
        out.append(round(h, 2))
        h *= 1.02
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(HERE, "..", "recordings", "vp_probe"))
    ap.add_argument("--camera", help="camera address (hex) from an earlier run in this game session")
    ap.add_argument("--provinces", help="comma-separated province ids")
    ap.add_argument("--offset", default="0.5,0.5", help="screen fraction to put the victory point at")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    fx, fy = (float(v) for v in a.offset.split(","))
    provinces = [int(v) for v in a.provinces.split(",")] if a.provinces else DEFAULT

    files = GameFiles()
    m = mapdata.load(files)
    vps = {}
    for s in m.states.values():
        for prov, v in (s.victory_points or {}).items():
            vps[int(prov)] = v
    where = spots(files)

    p = Process()
    g = GameWindow(p.pid)
    hoi4bridge.send("bridge.pause on")
    pos = int(a.camera, 16) if a.camera else find_camera(p, g)
    cam = Camera(p, pos)
    start = cam.read()
    print("camera at %x, fov %.4f" % (pos, cam.fov))

    g.focus()
    g.point(0.6, 0.012)     # over the top bar: no map tooltip, not at the edge (that pans)
    x0, y0, w, h = g.client_rect()
    cx, cy = x0 + round(fx * w), y0 + round(fy * h)
    box = (cx + CROP[0], cy + CROP[1], cx + CROP[2], cy + CROP[3])
    hs = heights()
    meta = {"version": hoi4bridge.send("bridge.version")[0], "screen": [w, h], "fov_rad": cam.fov,
            "offset": [fx, fy], "crop": CROP, "heights": hs, "provinces": {}}

    for prov in provinces:
        if prov not in where:
            print("no spot for", prov)
            continue
        x, z, kind = where[prov]
        crops = []
        for H in hs:
            lx, lz = cam.offset_look(x, z, H, fx, fy, (w, h))
            cam.put(lx, lz, H)
            cam.settle(H)
            got = cam.read()
            if abs(got[1] - H) > 0.01 or abs(got[3] - lx) > 0.01:
                raise RuntimeError("the camera moved on its own: %r" % (got,))
            crops.append(np.asarray(ImageGrab.grab(box, all_screens=True).convert("RGB")))
        np.savez_compressed(os.path.join(a.out, "%d.npz" % prov), heights=np.array(hs), crops=np.stack(crops))
        meta["provinces"][prov] = {"vp": vps.get(prov, 0), "x": x, "z": z, "unitstack": kind}
        print(prov, "vp", vps.get(prov), "done")
        # a full screenshot of the first height, to check nothing covers the centre
        if prov == provinces[0]:
            cam.put(*cam.offset_look(x, z, hs[0], fx, fy, (w, h)), hs[0])
            cam.settle(hs[0])
            ImageGrab.grab((x0, y0, x0 + w, y0 + h), all_screens=True).save(os.path.join(a.out, "first.png"))

    cam.put(start[3], start[5], start[1])
    with open(os.path.join(a.out, "vp_probe.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1)
    print("->", a.out)


if __name__ == "__main__":
    main()
