"""Find the player's per-frame root transform (read-only).

The joint palette refreshes every 3rd frame; the body is drawn every frame, so the
renderer must move the pose with a per-frame world transform.  This scans the whole
process for rigid transforms (3x4 with translation in column 3, or 4x4 with the
translation in row 3) that sit on the player's body, then samples them while the
player walks and keeps those that update every frame and travel with the body.

    python rootscan.py          (mod running, first person ON; walk in circles)
"""
import struct
import sys
import time

import numpy as np

import fp


def ortho(m):
    r = m[:, :3] if m.shape == (3, 4) else m[:3, :3]
    return (np.all(np.abs(np.linalg.norm(r, axis=1) - 1) < 0.02) and
            abs(float(r[0] @ r[1])) < 0.02 and abs(float(r[1] @ r[2])) < 0.02)


def main():
    p = fp.attach()
    st = fp._state()
    cave = int(st.get("cave") or 0)
    if st.get("pid") != p.pid or not cave:
        sys.exit("start the mod first")
    joint = struct.unpack("<Q", p.read(cave + fp.S_JOINT, 8))[0]
    if not joint:
        sys.exit("no head lock yet")
    import json, os
    cache = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dumps",
                         "rootcands.json")
    cands = []
    try:
        c = json.load(open(cache))
        if c["pid"] == p.pid:
            cands = [tuple(x) for x in c["cands"]]
            print("using %d cached candidates" % len(cands), flush=True)
    except (OSError, ValueError, KeyError):
        pass
    t0 = time.perf_counter()
    for base, size, prot, state, _ in ([] if cands else p.regions()):
        if state != 0x1000 or (prot & 0x100) or (prot & 0xFF) not in (0x04, 0x08, 0x40, 0x80):
            continue
        try:
            head = fp.bone(p, joint)
        except OSError:
            pass
        off = 0
        while off < size:
            n = min(16 << 20, size - off)
            d = p.try_read(base + off, n)
            start = base + off
            off += n
            if not d or len(d) < 64:
                continue
            a = np.frombuffer(d[: len(d) // 16 * 16], dtype=np.float32).reshape(-1, 4)
            if len(a) < 4:
                continue
            # 3x4: translation = column 3 of rows i..i+2
            tx, ty, tz = a[:-3, 3], a[1:-2, 3], a[2:-1, 3]
            for kind, (x, y, z) in (("3x4", (tx, ty, tz)),
                                    ("4x4", (a[3:, 0], a[3:, 1], a[3:, 2]))):
                dy = y - head[1]
                m = ((np.hypot(x - head[0], z - head[2]) < 0.6) & (dy < 0.1) & (dy > -2.3))
                for i in np.flatnonzero(m)[:20000]:
                    if kind == "3x4":
                        mm = a[i:i + 3].astype(float)
                    else:
                        mm = a[i:i + 4].astype(float)
                        if abs(mm[3, 3] - 1) > 1e-3 or np.any(np.abs(mm[:3, 3]) > 1e-3):
                            continue
                    if np.isfinite(mm).all() and ortho(mm):
                        cands.append((start + int(i) * 16, kind))
    json.dump({"pid": p.pid, "cands": cands}, open(cache, "w"))
    print("%d rigid transforms on the body in %.0f s; sampling 4 s - keep walking" % (
        len(cands), time.perf_counter() - t0), flush=True)
    if not cands:
        return

    sz = {"3x4": 48, "4x4": 64}
    pages = sorted({(addr & ~0xFFF) for addr, k in cands} |
                   {((addr + sz[k] - 1) & ~0xFFF) for addr, k in cands})

    def snap():
        mem = {}
        for pg in pages:
            try:
                mem[pg] = p.read(pg, 0x1000)
            except OSError:
                pass
        return mem

    def pos(mem, addr, kind):
        pg = addr & ~0xFFF
        n = sz[kind]
        if pg not in mem:
            return None
        if (addr + n - 1) & ~0xFFF != pg:
            nxt = mem.get(pg + 0x1000)
            if nxt is None:
                return None
            raw = (mem[pg] + nxt)[addr - pg:addr - pg + n]
        else:
            raw = mem[pg][addr - pg:addr - pg + n]
        f = struct.unpack("<%df" % (n // 4), raw)
        return np.array(f[12:15]) if kind == "4x4" else np.array([f[3], f[7], f[11]])

    first, last, changes = {}, {}, {}
    mem = snap()
    for c in cands:
        v = pos(mem, *c)
        if v is not None:
            first[c] = last[c] = v
            changes[c] = -1      # the first pass always differs from None
    live = list(first)
    lastraw = {c: None for c in live}
    f0 = struct.unpack("<Q", p.read(cave + fp.S_LOGI, 8))[0]
    h0 = fp.bone(p, joint)
    t0 = time.perf_counter()
    loops = 0
    while time.perf_counter() - t0 < 4.0:
        mem = snap()
        loops += 1
        for c in live:
            addr, kind = c
            pg = addr & ~0xFFF
            m = mem.get(pg)
            if m is None:
                continue
            o = addr - pg + (12 if kind == "4x4" else 0)
            raw = m[o + 36:o + 52] if kind == "4x4" else m[o:o + 48]   # translation part
            if raw != lastraw[c]:
                changes[c] += 1
                lastraw[c] = raw
    mem = snap()
    for c in live:
        v = pos(mem, *c)
        if v is not None:
            last[c] = v
    frames = struct.unpack("<Q", p.read(cave + fp.S_LOGI, 8))[0] - f0
    h1 = fp.bone(p, joint)
    head_travel = float(np.linalg.norm(h1 - h0))
    print("%d frames in 4 s, sampler %d passes (%d pages); head travelled %.2f m" % (
        frames, loops, len(pages), head_travel))
    if loops < frames * 2:
        print("WARNING: sampler slower than 2x frame rate - rates are underestimated")
    rows = []
    for c in live:
        travel = float(np.linalg.norm(last[c] - first[c]))
        rel = last[c] - h1
        rows.append((changes[c] / max(frames, 1), travel, c, rel))
    # every frame, and travelling with the head
    good = [r for r in rows if r[0] > 0.85 and abs(r[1] - head_travel) < 0.25 * head_travel + 0.05]
    print("\nupdate every frame and move with the body: %d" % len(good))
    for frac, travel, (addr, kind), rel in sorted(good, key=lambda r: -r[0])[:40]:
        print("0x%014X %s  %.2f of frames  travel %.2f m  head-rel (%.2f %.2f %.2f)" % (
            addr, kind, frac, travel, rel[0], rel[1], rel[2]))
    out = []
    for frac, travel, (addr, kind), rel in good:
        raw = struct.unpack("<16f" if kind == "4x4" else "<12f",
                            p.read(addr, 64 if kind == "4x4" else 48))
        m = np.array(raw).reshape(4, 4) if kind == "4x4" else np.array(raw).reshape(3, 4)
        up = m[1, :3] if kind == "4x4" else m[:3, 1]
        out.append(dict(addr=addr, kind=kind, rate=frac, travel=travel, rel=list(rel),
                        up=list(up)))
    import json as _j
    _j.dump(out, open(os.path.join(os.path.dirname(cache), "rootgood.json"), "w"), indent=1)
    upright = sorted([o for o in out if abs(o["up"][1]) > 0.995], key=lambda o: o["rel"][1])
    print()
    print("upright (no tilt), lowest first: %d" % len(upright))
    for o in upright[:30]:
        print("0x%014X %s rate %.2f travel %.2f head-rel (%.2f %.2f %.2f) up (%.3f %.3f %.3f)" % (
            o["addr"], o["kind"], o["rate"], o["travel"], *o["rel"], *o["up"]))
    hist = {}
    for r in rows:
        k = round(r[0] * 3) / 3
        hist[k] = hist.get(k, 0) + 1
    print("\nupdate-rate histogram (fraction of frames):",
          ", ".join("%.2f:%d" % kv for kv in sorted(hist.items())))


if __name__ == "__main__":
    main()
