"""Snapshot GoWR.exe's .data repeatedly, split by the camera's gameplay bit (read-only).

    python datasnap.py gate 30        then later:  python datasnap.py cutscene 40
    python datasnap.py analyze gate cutscene

For each run keeps, per dword, the first value and whether it ever varied - separately
for gameplay-bit-on and -off snapshots.  `analyze` lists dwords that are steady at one
value in normal play and during the scripted moment, and steady at a different value
during the cutscene.
"""
import os
import struct
import sys
import time

import numpy as np

import fp

DATA_RVA, DATA_SIZE = 0x24C2000, 69494272
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dumps")


def snap(p):
    raw = p.try_read(p.base + DATA_RVA, DATA_SIZE)
    if raw is None:                       # some pages may be unreadable: read in 1 MB pieces
        parts = []
        for off in range(0, DATA_SIZE, 1 << 20):
            n = min(1 << 20, DATA_SIZE - off)
            parts.append(p.try_read(p.base + DATA_RVA + off, n) or b"\0" * n)
        raw = b"".join(parts)
    return np.frombuffer(raw, dtype=np.uint32)


def record(label, secs):
    p = fp.attach()
    st = {}
    counts = {"on": 0, "off": 0}
    t0 = time.perf_counter()
    print("recording %.0f s ..." % secs, flush=True)
    while time.perf_counter() - t0 < secs:
        cam = p.u64(p.base + fp.CAM_SLOT)
        on = bool(p.u32(cam + 0x93C) & 0x100)
        a = snap(p)
        on2 = bool(p.u32(p.u64(p.base + fp.CAM_SLOT) + 0x93C) & 0x100)
        if on != on2:
            continue                      # flag flipped mid-read: ambiguous
        k = "on" if on else "off"
        if k not in st:
            st[k] = [a.copy(), np.zeros(a.shape, bool)]
        else:
            st[k][1] |= a != st[k][0]
        counts[k] += 1
    print("snapshots: gameplay %d, scripted/cutscene %d" % (counts["on"], counts["off"]))
    np.savez_compressed(os.path.join(OUT, "datasnap-%s.npz" % label),
                        **{"%s_first" % k: v[0] for k, v in st.items()},
                        **{"%s_var" % k: v[1] for k, v in st.items()})
    print("saved")


def analyze(gate, cut):
    g = np.load(os.path.join(OUT, "datasnap-%s.npz" % gate))
    c = np.load(os.path.join(OUT, "datasnap-%s.npz" % cut))
    steady = ~g["on_var"] & ~g["off_var"] & ~c["off_var"]
    same_play = g["on_first"] == g["off_first"]            # play == gate
    if "on_first" in c:
        steady &= ~c["on_var"]
        same_play &= c["on_first"] == g["on_first"]         # play in both runs agrees
    diff_cut = c["off_first"] != g["on_first"]
    idx = np.flatnonzero(steady & same_play & diff_cut)
    print("%d candidate dwords" % len(idx))
    for i in idx[:80]:
        rva = DATA_RVA + int(i) * 4
        print("  GoWR.exe+0x%07X  play/gate 0x%08X  cutscene 0x%08X" % (
            rva, int(g["on_first"][i]), int(c["off_first"][i])))


if __name__ == "__main__":
    if sys.argv[1] == "analyze":
        analyze(sys.argv[2], sys.argv[3])
    else:
        record(sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 30.0)
