"""Measure how the joint palette (head) lines up in time with each per-frame root copy.

Read-only.  Run with the mod running and ROOT LOCK on.  While it records, alternate
standing still and sprinting for 8 seconds.

For each pose update at frame f: offset_k = head - root(f + k).  With the right k the
horizontal offset stays the same standing or sprinting; a wrong k swings it by
speed x error.  k < 0: the pose matches an older root; k > 0: a newer one (the root
copy trails the pose).  Done for every upright root copy found earlier.
"""
import json
import os
import struct
import sys
import time

import numpy as np

import fp

HERE = os.path.dirname(os.path.abspath(__file__))


def main(seconds=12.0):
    p = fp.attach()
    cave = int(fp._state()["cave"])
    root = struct.unpack("<Q", p.read(cave + fp.S_ROOT, 8))[0]
    joint = struct.unpack("<Q", p.read(cave + fp.S_JOINT, 8))[0]
    if not root or not joint:
        sys.exit("no ROOT LOCK yet - walk until the mod prints it")
    # every upright root-like copy the mod's own search would accept
    rl = fp.RootLock.__new__(fp.RootLock)
    rl.p, rl.cave = p, cave

    class _R:
        validated, palette = True, 1
    rig = _R()
    rig.addr = lambda: joint
    rl.rig = rig
    print("finding root copies (~1 min, keep still or walk, either is fine) ...", flush=True)
    copies = sorted(set(rl.scan()) | {root})
    print("%d copies; RECORDING NOW for %.0f s: stop / sprint / stop / sprint ..." % (
        len(copies), seconds), flush=True)
    pages = sorted({a & ~0xFFF for a in copies} | {(a + 63) & ~0xFFF for a in copies})
    rec = []          # (frame, head xyz, {copy: xyz})
    lastf = -1
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        f = struct.unpack("<Q", p.read(cave + fp.S_LOGI, 8))[0]
        if f == lastf:
            continue
        mem = {}
        for pg in pages:
            try:
                mem[pg] = p.read(pg, 0x1000)
            except OSError:
                pass
        h = fp.bone(p, joint)
        rs = {}
        for a in copies:
            pg = a & ~0xFFF
            b = mem.get(pg, b"") + mem.get(pg + 0x1000, b"")
            o = a - pg + 48
            if len(b) >= o + 12:
                rs[a] = np.array(struct.unpack("<3f", b[o:o + 12]))
        rec.append((f, h, rs))
        lastf = f
    json.dump([(f, h.tolist(), {hex(a): v.tolist() for a, v in rs.items()}) for f, h, rs in rec],
              open(os.path.join(HERE, "..", "dumps", "posedelay-raw.json"), "w"))
    fs = [r[0] for r in rec]
    print("%d frames (%d missed by the sampler)" % (len(fs), (fs[-1] - fs[0] + 1) - len(fs)))
    poses, lasth = [], None
    for f, h, _ in rec:
        if lasth is None or np.any(h != lasth):
            poses.append((f, h))
            lasth = h
    byf = {f: rs for f, _, rs in rec}
    print("%d pose updates" % len(poses))
    results = []
    for a in copies:
        row = []
        for k in range(-4, 5):
            offs = [h - byf[f + k][a] for f, h in poses if (f + k) in byf and a in byf[f + k]]
            if len(offs) < 10:
                row.append(None)
                continue
            o = np.array(offs)[:, [0, 2]]
            row.append(float(np.sqrt(((o - o.mean(axis=0)) ** 2).sum(axis=1).mean())) * 100)
        results.append((a, row))
    print("spread of the horizontal head-root offset, cm  (k = root frame relative to pose)")
    print("copy              " + " ".join("%6d" % k for k in range(-4, 5)))
    for a, row in sorted(results, key=lambda r: min(x for x in r[1] if x is not None)):
        mark = "  <- in use" if a == root else ""
        print("0x%014X  " % a + " ".join("%6.1f" % x if x is not None else "     -" for x in row)
              + mark)


if __name__ == "__main__":
    main()
