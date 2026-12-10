"""Log what builds up over a long HOI4 session: frame time, process memory, and live objects per C++ class.

    python sessionlog.py [--out DIR] [--frames-every 60] [--scan-every 600] [--min-count 20]
    python sessionlog.py report DIR

Question it answers: why paused frames get slow after hours of play although a fresh load of the same save is
smooth. Runs beside the game until Ctrl+C; survives game restarts (rows carry the game's pid, so a restart and
reload of the same save gives the fresh baseline in the same files).

Writes to DIR (default recordings/session_YYYYMMDD_HHMM):
- frames.tsv  every FRAMES_EVERY s: bridge.frames over the window. hour_ticks = 0 means the game was paused the
  whole window, and those rows are the ones to compare. work_* = the frame's own CPU time (no vsync wait).
  Camera, zoom, map mode and open panels change frame time too, so look at trends, not single rows.
- process.tsv every SCAN_EVERY s: private bytes, working set, handles, GDI/USER objects, threads, and scan_s.
- classes.tsv every SCAN_EVERY s: count of 8-byte-aligned pointers to each class's primary vtable in the
  game's private memory (classes with at least MIN_COUNT). That is live objects of the class, plus freed ones
  whose memory wasn't reused yet (and objects embedded in others). A class that keeps growing while the game
  state doesn't is a leak or an ever-growing container; compare with the same save freshly loaded.

The scan reads the whole private heap (several GB, 10-30 s on another core); it does not pause the game.
`report DIR` prints paused frame time per pid over time, memory growth, and the classes that grew most.
"""
import argparse
import csv
import ctypes
import ctypes.wintypes as W
import datetime as dt
import os
import struct
import sys
import time

import numpy as np

import _bridge  # noqa: F401  (puts the bridge client and hoi4rec on sys.path)

import hoi4bridge
from hoi4rec.memory import MEM_PRIVATE, GameNotRunning, Process

HERE = os.path.dirname(os.path.abspath(__file__))
FRAME_COLS = ["work_mean", "work_p50", "work_p95", "work_max", "interval_mean", "interval_p50", "interval_p95",
              "interval_max"]

# ---------------------------------------------------------------- process counters


class _PMC(ctypes.Structure):
    _fields_ = [("cb", W.DWORD), ("PageFaultCount", W.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]


_psapi = ctypes.WinDLL("psapi")
_psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), W.DWORD]
_k32 = ctypes.WinDLL("kernel32")
_k32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(W.DWORD)]
_u32 = ctypes.WinDLL("user32")
_u32.GetGuiResources.argtypes = [ctypes.c_void_p, W.DWORD]


class _PE32(ctypes.Structure):
    _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", W.LONG), ("dwFlags", W.DWORD),
                ("szExeFile", ctypes.c_char * 260)]


_k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
_k32.Process32First.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32)]
_k32.Process32Next.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32)]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]


def thread_count(pid):
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
    pe = _PE32()
    pe.dwSize = ctypes.sizeof(pe)
    try:
        ok = _k32.Process32First(snap, ctypes.byref(pe))
        while ok:
            if pe.th32ProcessID == pid:
                return pe.cntThreads
            ok = _k32.Process32Next(snap, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(snap)
    return ""


def process_counters(proc):
    pmc = _PMC()
    pmc.cb = ctypes.sizeof(pmc)
    _psapi.GetProcessMemoryInfo(proc.h, ctypes.byref(pmc), pmc.cb)
    hc = W.DWORD()
    _k32.GetProcessHandleCount(proc.h, ctypes.byref(hc))
    try:
        threads = thread_count(proc.pid)
    except Exception:
        threads = ""
    return {"private_mb": round(pmc.PrivateUsage / 2**20, 1), "working_set_mb": round(pmc.WorkingSetSize / 2**20, 1),
            "handles": hc.value, "gdi": _u32.GetGuiResources(proc.h, 0), "user": _u32.GetGuiResources(proc.h, 1),
            "threads": threads}


# ---------------------------------------------------------------- RTTI class census


def primary_vtables(proc):
    """{vtable address: class name} for every class in the exe with RTTI (primary vtables only: COL offset 0)."""
    image = proc.read(proc.base, proc.size)
    if not image:
        raise RuntimeError("cannot read the exe image")
    n4 = len(image) // 4
    a = np.frombuffer(image, dtype="<i4", count=n4)
    # x64 CompleteObjectLocator: signature 1, offset, cdOffset, type rva, hierarchy rva, self rva. Its self rva
    # equals its own position, which finds them all without false hits.
    idx = np.nonzero(a[:-5] == 1)[0]
    idx = idx[a[idx + 5] == idx * 4]
    idx = idx[a[idx + 1] == 0]
    col_addr = {proc.base + int(i) * 4: int(a[i + 3]) for i in idx}
    q = np.frombuffer(image, dtype="<u8", count=len(image) // 8)
    keys = np.array(sorted(col_addr), dtype=np.uint64)
    pos = np.nonzero(np.isin(q, keys))[0]
    out = {}
    for p in pos:
        col = int(q[p])
        td = col_addr[col]
        raw = image[td + 0x10:td + 0x10 + 256].split(b"\0")[0].decode("latin-1")
        for pre in (".?AV", ".?AU"):
            if raw.startswith(pre):
                raw = raw[len(pre):]
        if raw.endswith("@@"):
            raw = raw[:-2]
        out[proc.base + int(p) * 8 + 8] = raw
    return out


def class_census(proc, vtables, chunk=1 << 24):
    """{class name: count of aligned pointers to its vtable in private memory}."""
    keys = np.array(sorted(vtables), dtype=np.uint64)
    lo, hi = keys[0], keys[-1]
    counts = np.zeros(len(keys), dtype=np.int64)
    for base, size in list(proc.regions((MEM_PRIVATE,))):
        for off in range(0, size, chunk):
            b = proc.read(base + off, min(chunk, size - off))
            if not b:
                continue
            v = np.frombuffer(b, dtype="<u8", count=len(b) // 8)
            v = v[(v >= lo) & (v <= hi)]
            if not len(v):
                continue
            i = np.searchsorted(keys, v)
            hit = keys[np.minimum(i, len(keys) - 1)] == v
            if hit.any():
                np.add.at(counts, i[hit], 1)
    out = {}
    for k, c in zip(keys, counts):
        if c:
            name = vtables[int(k)]
            out[name] = out.get(name, 0) + int(c)   # a class can have several vtables (templates, dupes)
    return out


# ---------------------------------------------------------------- logging


class Tsv:
    def __init__(self, path, cols):
        new = not os.path.exists(path)
        self.f = open(path, "a", newline="", encoding="utf-8")
        self.w = csv.writer(self.f, delimiter="\t", lineterminator="\n")
        if new:
            self.w.writerow(cols)
            self.f.flush()

    def row(self, *vals):
        self.w.writerow(vals)
        self.f.flush()


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def game_date():
    try:
        tag = hoi4bridge.player_tag()
        r = hoi4bridge.query(f'{tag} = {{ log = "[GetDateText]" }}')
        return r[0].strip() if r else ""
    except Exception:
        return ""


def run(args):
    out = args.out or os.path.join(HERE, "..", "recordings", "session_" + dt.datetime.now().strftime("%Y%m%d_%H%M"))
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    frames = Tsv(os.path.join(out, "frames.tsv"), ["time", "pid", "date", "secs", "frames", "hour_ticks"] + FRAME_COLS)
    procs = Tsv(os.path.join(out, "process.tsv"), ["time", "pid", "date", "private_mb", "working_set_mb", "handles",
                                                   "gdi", "user", "threads", "scan_s"])
    classes = Tsv(os.path.join(out, "classes.tsv"), ["time", "pid", "class", "count"])
    print("logging to", out, "(Ctrl+C stops)")

    proc, vtables, started, next_scan = None, None, False, 0.0
    while True:
        try:
            if proc is None:
                proc = Process()
                print(now(), "game pid", proc.pid, "- reading RTTI")
                vtables = primary_vtables(proc)
                print(now(), len(vtables), "classes with RTTI")
                started, next_scan = False, 0.0
            if not started:
                hoi4bridge.frames(reset=True)   # raises BridgeUnavailable until the bridge's pipe is up
                started = True
                time.sleep(args.frames_every)
                continue
            f = hoi4bridge.frames(reset=True)
            date = game_date()
            frames.row(now(), proc.pid, date, f.get("secs"), int(f.get("frames", 0)), int(f.get("hour_ticks", 0)),
                       *[f.get(c) for c in FRAME_COLS])
            state = "paused" if f.get("hour_ticks", 0) == 0 else "running"
            print(f"{now()} {date} {state}: work p50={f.get('work_p50')} p95={f.get('work_p95')} ms, "
                  f"{f.get('frames', 0) / max(f.get('secs', 1), 0.001):.0f} fps")
            if time.monotonic() >= next_scan:
                t = time.monotonic()
                census = class_census(proc, vtables)
                scan_s = round(time.monotonic() - t, 1)
                pc = process_counters(proc)
                procs.row(now(), proc.pid, date, pc["private_mb"], pc["working_set_mb"], pc["handles"], pc["gdi"],
                          pc["user"], pc["threads"], scan_s)
                stamp = now()
                for name, c in sorted(census.items(), key=lambda kv: -kv[1]):
                    if c >= args.min_count:
                        classes.row(stamp, proc.pid, name, c)
                print(f"{now()} scan {scan_s}s: private {pc['private_mb']} MB, {len(census)} classes, "
                      f"handles {pc['handles']}, gdi {pc['gdi']}")
                next_scan = time.monotonic() + args.scan_every
                # The frames window included the scan; start a fresh one so no row mixes the two.
                hoi4bridge.frames(reset=True)
            time.sleep(args.frames_every)
        except KeyboardInterrupt:
            print("stopped; files in", out)
            return
        except (hoi4bridge.BridgeUnavailable, GameNotRunning, OSError) as e:
            if proc is not None:
                print(now(), "game gone or bridge down:", e)
            proc, started = None, False
            time.sleep(15)
        except hoi4bridge.BridgeError as e:
            print(now(), "bridge error (old bridge without bridge.frames?):", e)
            time.sleep(60)


# ---------------------------------------------------------------- report


def read(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def report(d):
    fr = [r for r in read(os.path.join(d, "frames.tsv")) if r["hour_ticks"] == "0" and r["work_p50"]]
    print("Paused windows (work ms = the frame's CPU time):")
    print(f"  {'time':19} {'pid':>6} {'date':>18} {'fps':>5} {'p50':>6} {'p95':>6} {'max':>7}")
    for r in fr:
        fps = float(r["frames"]) / max(float(r["secs"]), 0.001)
        print(f"  {r['time']:19} {r['pid']:>6} {r['date']:>18} {fps:5.0f} {float(r['work_p50']):6.1f} "
              f"{float(r['work_p95']):6.1f} {float(r['work_max']):7.1f}")
    pr = read(os.path.join(d, "process.tsv"))
    print("\nProcess:")
    for r in pr:
        print(f"  {r['time']} pid {r['pid']} {r['date']}: private {r['private_mb']} MB, ws {r['working_set_mb']} MB, "
              f"handles {r['handles']}, gdi {r['gdi']}, user {r['user']}, threads {r['threads']}")
    cl = read(os.path.join(d, "classes.tsv"))
    by_pid = {}
    for r in cl:
        by_pid.setdefault(r["pid"], {}).setdefault(r["time"], {})[r["class"]] = int(r["count"])
    for pid, scans in by_pid.items():
        times = sorted(scans)
        if len(times) < 2:
            continue
        a, b = scans[times[0]], scans[times[-1]]
        growth = sorted(((b.get(k, 0) - a.get(k, 0), k) for k in set(a) | set(b)), reverse=True)
        print(f"\nClasses that grew most in pid {pid}, {times[0]} -> {times[-1]}:")
        for g, k in growth[:40]:
            if g <= 0:
                break
            print(f"  {g:+9d}  {a.get(k, 0):9d} -> {b.get(k, 0):9d}  {k}")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "report":
        if len(sys.argv) < 3:
            sys.exit("usage: sessionlog.py report DIR")
        report(sys.argv[2])
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="output folder (default recordings/session_YYYYMMDD_HHMM)")
    ap.add_argument("--frames-every", type=float, default=60, help="seconds per frame-timing row")
    ap.add_argument("--scan-every", type=float, default=600, help="seconds between class scans")
    ap.add_argument("--min-count", type=int, default=20, help="smallest class count written")
    run(ap.parse_args())


if __name__ == "__main__":
    main()
