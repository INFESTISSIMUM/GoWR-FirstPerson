"""Record the camera object around a scripted moment / cutscene (read-only).

    python camrec.py gate 25      label, seconds

Samples the active camera pointer and its whole object (first 0x2000 bytes) as fast as
it can.  Saves the transitions of cam+0x93C and, for every dword that changes when the
gameplay bit drops, its value before / during / after.  Compare a scripted moment with a
real cutscene to find what tells them apart.
"""
import json
import os
import struct
import sys
import time

import fp

SIZE = 0x2000


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "rec"
    secs = float(sys.argv[2]) if len(sys.argv) > 2 else 25.0
    p = fp.attach()
    samples = []                     # (t, camptr, bytes)
    t0 = time.perf_counter()
    print("recording %.0f s ..." % secs, flush=True)
    while time.perf_counter() - t0 < secs:
        cam = p.u64(p.base + fp.CAM_SLOT)
        try:
            b = p.read(cam, SIZE)
        except OSError:
            b = b""
        samples.append((time.perf_counter() - t0, cam, b))
        time.sleep(0.004)
    flag = lambda b: struct.unpack_from("<I", b, 0x93C)[0] if len(b) >= 0x940 else None
    # transitions of the active camera and the flag word
    print("%d samples" % len(samples))
    print("transitions (t s, camera object, cam+0x93C):")
    last = None
    for t, cam, b in samples:
        key = (cam, flag(b))
        if key != last:
            print("  %6.2f  0x%X  0x%X" % (t, cam, key[1] if key[1] is not None else -1))
            last = key
    # segments: gameplay (bit set) vs not
    off = [i for i, (t, c, b) in enumerate(samples) if b and not (flag(b) & 0x100)]
    out = {"label": label, "transitions": []}
    if off:
        i0, i1 = off[0], off[-1]
        before = [s for s in samples[:i0] if s[2]][-20:]
        during = [samples[i] for i in off if samples[i][2]]
        after = [s for s in samples[i1 + 1:] if s[2]][:20]
        print("gameplay bit off from %.2f to %.2f s (%.2f s)" % (
            samples[i0][0], samples[i1][0], samples[i1][0] - samples[i0][0]))

        def dwords(s):
            return struct.unpack("<%dI" % (SIZE // 4), s[2][:SIZE])
        if before and during and after and all(len(s[2]) == SIZE for s in before + during + after):
            B = [dwords(s) for s in before]
            D = [dwords(s) for s in during]
            A = [dwords(s) for s in after]
            rows = []
            for k in range(SIZE // 4):
                bset = {x[k] for x in B}
                dset = {x[k] for x in D}
                aset = {x[k] for x in A}
                # stable before and during, different between them = a state field
                if len(bset) == 1 and len(dset) <= 2 and not (bset & dset):
                    rows.append((k * 4, sorted(bset), sorted(dset), sorted(aset)))
            print("fields steady in gameplay that change during the event:")
            for off_, b_, d_, a_ in rows[:60]:
                f = lambda v: "0x%X/%.3g" % (v, struct.unpack("<f", struct.pack("<I", v))[0])
                print("  +0x%04X  before %s  during %s  after %s" % (
                    off_, ",".join(map(f, b_)), ",".join(map(f, d_)), ",".join(map(f, a_[:2]))))
            out["fields"] = rows
        if samples[i0][1] != (before[-1][1] if before else None):
            print("the active camera OBJECT changed at the event")
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dumps",
                        "camrec-%s.json" % label)
    out["transitions"] = [(t, c, flag(b)) for t, c, b in samples]
    json.dump(out, open(path, "w"))
    print("saved", os.path.normpath(path))


if __name__ == "__main__":
    main()
