"""Does the game still track look input during a scripted section?  (read-only)

    python lookrec.py 30

Samples the camera object (first 0x2000 bytes) ~100x/s with the gameplay bit, the game
mode, and (if a controller is connected) the right stick via XInput.  The player alternates
"look around" and "hold still" during the scripted section.  Reports float fields that
change during the scripted section, ranked by how well their motion follows the look
input (stick when present; otherwise by how they change only in bursts).
"""
import ctypes
import json
import os
import struct
import sys
import time

import numpy as np

import fp

SIZE = 0x2000


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_uint), ("Gamepad", XINPUT_GAMEPAD)]


MOUSE = {"dx": 0, "dy": 0, "last": None}


def mouse_hook_thread():
    """Low-level mouse hook: accumulate raw movement (ground truth for mouse look)."""
    import ctypes.wintypes as w
    import threading

    class MSLL(ctypes.Structure):
        _fields_ = [("pt", w.POINT), ("mouseData", w.DWORD), ("flags", w.DWORD),
                    ("time", w.DWORD), ("extra", ctypes.c_void_p)]
    PROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, w.WPARAM, w.LPARAM)
    u32 = ctypes.windll.user32
    u32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, w.WPARAM, w.LPARAM]
    u32.CallNextHookEx.restype = ctypes.c_ssize_t
    u32.SetWindowsHookExW.argtypes = [ctypes.c_int, PROC, ctypes.c_void_p, w.DWORD]
    u32.SetWindowsHookExW.restype = ctypes.c_void_p

    def run():
        @PROC
        def cb(code, wp, lp):
            if code == 0 and wp == 0x200:                 # WM_MOUSEMOVE
                m = ctypes.cast(lp, ctypes.POINTER(MSLL)).contents
                if not (m.flags & 1):                     # skip injected (re-centring)
                    if MOUSE["last"] is not None:
                        MOUSE["dx"] += abs(m.pt.x - MOUSE["last"][0])
                        MOUSE["dy"] += abs(m.pt.y - MOUSE["last"][1])
                    MOUSE["last"] = (m.pt.x, m.pt.y)
            return u32.CallNextHookEx(None, code, wp, lp)
        MOUSE["cb"] = cb
        u32.SetWindowsHookExW(14, cb, None, 0)            # WH_MOUSE_LL
        msg = w.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            pass
    threading.Thread(target=run, daemon=True).start()


def xinput():
    for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
        try:
            return ctypes.WinDLL(name)
        except OSError:
            pass
    return None


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
    p = fp.attach()
    xi = xinput()
    pad = None
    if xi:
        s = XINPUT_STATE()
        for i in range(4):
            if xi.XInputGetState(i, ctypes.byref(s)) == 0:
                pad = i
                break
    print("controller:", "XInput #%d" % pad if pad is not None else "none (mouse)", flush=True)
    mouse_hook_thread()
    rows = []
    t0 = time.perf_counter()
    print("recording %.0f s ..." % secs, flush=True)
    while time.perf_counter() - t0 < secs:
        cam = p.u64(p.base + fp.CAM_SLOT)
        try:
            b = p.read(cam, SIZE)
        except OSError:
            continue
        rx = ry = 0
        if pad is not None:
            s = XINPUT_STATE()
            if xi.XInputGetState(pad, ctypes.byref(s)) == 0:
                rx, ry = s.Gamepad.sThumbRX, s.Gamepad.sThumbRY
        mode = p.u32(p.base + fp.GAME_MODE)
        if pad is None:                                   # mouse: movement since last sample
            rx, ry = MOUSE["dx"], MOUSE["dy"]
            MOUSE["dx"] = MOUSE["dy"] = 0
        rows.append((time.perf_counter() - t0, cam, b, rx, ry, mode))
        time.sleep(0.01)
    F = np.array([np.frombuffer(r[2], dtype=np.float32) for r in rows])
    bit = np.array([struct.unpack_from("<I", r[2], 0x93C)[0] & 0x100 for r in rows]) > 0
    mode = np.array([r[5] for r in rows])
    stick = np.array([[r[3], r[4]] for r in rows], dtype=float)
    stick /= 32767.0 if pad is not None else max(1.0, float(np.percentile(np.abs(stick), 95)))
    print("look input seen on %d samples" % int((np.linalg.norm(stick, axis=1) > 0.25).sum()))
    t = np.array([r[0] for r in rows])
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dumps", "lookrec.npz")
    np.savez_compressed(path, F=F, bit=bit, mode=mode, stick=stick, t=t)
    print("transitions (t, gameplay bit, mode):")
    last = None
    for i in range(len(rows)):
        k = (bool(bit[i]), int(mode[i]))
        if k != last:
            print("  %6.2f  bit %s  mode %d" % (t[i], "on " if k[0] else "off", k[1]))
            last = k
    scripted = ~bit                      # any non-plain camera: scripted or cinematic
    print("%d samples, camera not plain gameplay in %d" % (len(rows), scripted.sum()))
    if scripted.sum() < 20:
        print("no scripted section captured")
        return
    S = F[scripted]
    st = stick[scripted]
    dF = np.abs(np.diff(S, axis=0))
    finite = np.isfinite(S).all(axis=0) & (np.abs(S).max(axis=0) < 1e6)
    moving = (dF > 1e-6).any(axis=0) & finite
    out = []
    active = np.linalg.norm(st[1:], axis=1) > 0.25
    for k in np.flatnonzero(moving):
        d = dF[:, k]
        frac = float((d > 1e-6).mean())
        if active.any() and (~active).any():
            ratio = float(d[active].mean() / (d[~active].mean() + 1e-9))
        else:
            ratio = float("nan")
        out.append((k * 4, frac, ratio, float(S[:, k].min()), float(S[:, k].max())))
    key = (lambda r: -r[2] if r[2] == r[2] else 0)
    out.sort(key=key)
    print("offset   changes-on   moving/still   range")
    for off, frac, ratio, lo, hi in out[:40]:
        print("+0x%04X   %5.0f%%     %8.1f       %.3f .. %.3f" % (off, frac * 100, ratio, lo, hi))
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dumps", "lookrec.npz")
    np.savez_compressed(path, F=F, bit=bit, mode=mode, stick=stick,
                        t=np.array([r[0] for r in rows]))
    print("saved", os.path.normpath(path))


if __name__ == "__main__":
    main()
