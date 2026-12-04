"""Is the rendered camera really at the head?  Reads the matrices the renderer got.

  python verify.py

Prints, once a second: where the game's camera object thinks it is, where the
render camera's matrix says it is, and where the head joint is.  If the hook is
doing its job, the render position and the head position differ by the eye
offsets (0.2 m up, 0.35 m forward) and not by metres.
"""
import json
import struct
import time

import numpy as np

import fp


def main():
    p = fp.attach()
    st = json.load(open(fp.STATE))
    cave = st["cave"]
    cam = p.u64(p.base + fp.CAM_SLOT)
    rcam = p.u64(cam + 0x880)
    print("cam 0x%X  render cam 0x%X  cave 0x%X" % (cam, rcam, cave))
    print("time   hook/s  cam-pos              render-pos           |render-head|  |cam-render|")
    for _ in range(20):
        n0 = struct.unpack("<Q", p.read(cave + fp.S_COUNT, 8))[0]
        t = time.time()
        m = struct.unpack("<16f", p.read(cam + 0xEC0, 64))
        try:
            r = struct.unpack("<16f", p.read(rcam + 0x60, 64))
        except OSError:
            r = None
        joint = struct.unpack("<Q", p.read(cave + fp.S_JOINT, 8))[0]
        head = fp.bone(p, joint) if joint else None
        time.sleep(1.0)
        n1 = struct.unpack("<Q", p.read(cave + fp.S_COUNT, 8))[0]
        cp = np.array(m[12:15])
        rp = np.array(r[12:15]) if r else None
        dh = "   -   " if head is None else "%.3f m" % float(np.linalg.norm(rp - head)) if rp is not None else "?"
        dc = "   -   " if rp is None else "%.3f m" % float(np.linalg.norm(rp - cp))
        print("%5.1f  %5d  %s  %s  %s  %s" % (
            time.time() - t, n1 - n0,
            " ".join("%6.2f" % v for v in cp),
            " ".join("%6.2f" % v for v in rp) if rp is not None else "   ?",
            dh, dc), flush=True)


if __name__ == "__main__":
    main()
