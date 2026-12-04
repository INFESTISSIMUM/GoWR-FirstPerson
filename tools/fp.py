"""God of War Ragnarok (PC, build 1.0.668.5700) - first-person camera.

GoWR.exe+0x5078D0 copies the finished view matrix into the render camera.  Eight
bytes there are redirected into a small code cave that, on the game's own thread
and after the copy, moves the eye to the character's head bone plus your offsets
and writes it into the render camera too.  One ordered write per frame, so the
camera cannot lag behind or fight the game.  Nothing on disk is touched and no
DLL is loaded.

  python fp.py            run it (leave it open while playing)
  python fp.py remove     put the patched instruction back
  python fp.py status     is the hook installed, is it firing

Numpad: 8/2 up/down, 4/6 left/right, 9/3 forward/back, 7/1 fov,
        5 reset, 0/. step bone, * first person on/off
"""
import ctypes
import ctypes.wintypes as w
import json
import math
import os
import struct
import sys
import threading
import time

import warnings

import keystone
import numpy as np

warnings.filterwarnings("ignore", category=RuntimeWarning)
np.seterr(all="ignore")     # the memory scan multiplies raw floats; noise is expected

KS = keystone.Ks(keystone.KS_ARCH_X86, keystone.KS_MODE_64)

import winmem as W

CAM_SLOT = 0x4025928        # -> camera object
# Game mode (dword).  1 in gameplay, including scripted moments where the camera's
# gameplay bit drops (squeezing through a gate); a flag-driven switch at 0x140377A6D /
# 0x140378170 saves it and sets 6 for cinematics, restoring it afterwards.  Measured.
GAME_MODE = 0x24C2900


def _state_dir():
    """A fixed location: TEMP differs between a shell and a double-clicked exe,
    which quietly split the saved settings into two files."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "GoWR-FirstPerson")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        return os.environ.get("TEMP", ".")
    return d


STATE = os.path.join(_state_dir(), "state.json")

# Built-in per-character defaults, keyed by body height (see Rig.signature).
DEFAULT_CHARS = {         # tuned in game by the owner, 2026-12-03 (root lock + near clip)
    "h1.6": dict(up=-0.11, along=-0.14, side=0.0, fov=105.0, fov_on=True, lead=1.0,
                 near=0.09, rlead=2.0),                       # Atreus
    "h2.0": dict(up=-0.08, along=-0.16, side=0.0, fov=105.0, fov_on=True, lead=1.0,
                 near=0.16, rlead=2.0),                       # Kratos
}
# Head bone by skeleton size.  Each character's own palette keeps the head at a fixed
# index (measured across loads and cutscenes: Atreus 1083 -> 274, Kratos 895 -> 278, the
# topmost joint of the palette in both).  Picking by index needs no camera anchor, so it
# also works crouched and in scripted moments.  New ones are learned (state "heads").
KNOWN_HEADS = {1083: 274, 895: 278}
HEAD_TOP_RANK = 5          # a remembered head must be among the palette's 5 highest joints
HEAD_NEAR_ANCHOR = 2.5     # ... and within this many metres (horizontally) of the body point
                           # (the camera target drifts ~1 m off the body in combat)
PALETTE_REGION = 32 << 20  # every character palette seen lived in a 32 MiB heap region

# near clip presets (metres), cycled with numpad /.  0 = the game's own near plane.
NEAR_MIN, NEAR_MAX, NEAR_STEP = 0.05, 0.40, 0.01   # numpad / = +1 cm, Ctrl + / = -1 cm
NEAR_DEFAULT = 0.16

# writer state block, offsets inside the cave
S_ENABLED, S_STOP, S_COUNT = 0x000, 0x004, 0x008
S_BASE, S_UP, S_ALONG, S_SIDE = 0x020, 0x040, 0x050, 0x060
S_FOV, S_FOVEN = 0x070, 0x074
S_HIDEN, S_HIDELIST = 0x080, 0x090      # n bones, then n qword addresses
S_SCRIPTED, S_HRAD = 0x084, 0x088
S_CAM = 0x0A0                # the camera object this hook is allowed to touch
S_JOINT = 0x320              # -> head joint record (past the 80-entry hide list); 0 = S_BASE
# near clip (second hook) and the per-frame log - all past the hide list (0x090..0x310)
S_NEAR, S_NEAREN = 0x340, 0x344          # metres; 1 = raise the game's near plane to S_NEAR
S_NEARHITS = 0x348                       # qword: near hook hits on the main view
S_NEARGAME = 0x350                       # the game's own near value, last frame
S_LOGI = 0x358                           # qword: per-frame log write index
# root lock (see ASM): all before CAVE_CODE
S_ROOT = 0x360                           # qword -> player's root 4x4 (translation row at +48); 0 = off
S_ROOTHITS = 0x368                       # qword: frames placed from the root
S_HPREV = 0x370                          # vec4: head as of the last pose update
S_ROFF = 0x380                           # vec4: head - root at that update (w = -1)
S_W1 = 0x390                             # vec4 (0,0,0,1): restores w after the add
S_OFFA = 0x3A0                           # vec4: offset the blend starts from
S_K, S_N, S_ONE = 0x3B0, 0x3B4, 0x3B8    # floats: frames since update, update period, 1.0
S_NMIN, S_NMAX, S_FRESH = 0x3BC, 0x3C0, 0x3C4   # 1.0, 6.0, int 1 = take the next offset as is
S_RPREV = 0x3D0                          # vec4: root position last frame
S_LEADV = 0x3E0                          # vec4 (l, l, l, 0): frames of lead along root velocity
RLEAD_DEFAULT, RLEAD_STEP = 2.0, 0.5
NEAR_CODE = 0x800                        # second hook's code
LOG_OFF, LOG_N, LOG_SZ = 0xA00, 32, 32   # 32 entries: head xyz, anchor xyz, pad, tsc
HIDE_ON = False             # the palettes we can see are not the ones skinned
HIDE_SLOTS, HIDE_RADIUS = 80, 0.30
RENDER_MATCH = 0.06         # a render-palette joint this close to the bone is it
SCRIPTED_IN, SCRIPTED_OUT = 4.0, 3.0    # metres between head and camera anchor
CAVE_CODE = 0x400
MEM_COMMIT_RESERVE, PAGE_RWX = 0x3000, 0x40

# the character rig: 48-byte joint records, three basis rows with the
# translation in the 4th slot of each row
STRIDE, MIN_RUN, MAX_JOINTS = 48, 100, 1600
HEAD_JOINT = 176           # tuned in game on this rig
TAU = 0.030                # smoothing of the 20 Hz bone tick, seconds
MAX_DIST = 3.0             # the camera anchor wanders; give the rig this much slack
HEAD_UP, HEAD_ALONG = 0.12, -0.35   # eye just in front of the face (along<0 = forward)
DEFAULT_FOV = 100.0         # degrees; 7/1 adjust it (50..140)

KEYS = dict(up=0x68, down=0x62, left=0x64, right=0x66, fwd=0x69, back=0x63,
            fovinc=0x67, fovdec=0x61, reset=0x65, jprev=0x60, jnext=0x6E, toggle=0x6A,
            leadmore=0x6B, leadless=0x6D,      # numpad + / -
            near=0x6F)                         # numpad /
STEP, STEP_SIDE, FOV_STEP = 0.01, 0.01, 5.0     # metres; fov step is in degrees

# cam+0xC20 stores the fov in degrees, but the value the tick converts into it is
# 18 / tan(fov/2): feeding degrees straight in narrowed the view instead of
# widening it (120 -> 17 deg).  Verified against the field for 40..160.
FOCAL = 18.0

def fov_param(deg):
    return FOCAL / math.tan(math.radians(max(1.0, deg)) / 2.0)

# The game builds the view matrix at cam+0xEC0 and then GoWR.exe+0x5078D0 copies
# that 4x4 into the render camera at [cam+0x880]+0x60.  A thread that rewrites
# cam+0xEF0 from outside loses that race: the copy happens in the same thread
# right after the build, so the renderer never sees the rewritten value.  The
# hook sits on the instruction immediately after that copy and moves the eye on
# the game's own thread, once per frame, in the right order.
HOOK_SITE = 0x14050841E    # movss xmm0,[rsp+0x60] (6 bytes) - immediately after
HOOK_RET = 0x140508424     # the tick copies the finished 4x4 into the camera
HOOK_LEN = 6
HOOK_ORIG = bytes.fromhex("f30f10442460")
HOOK_STOLEN = "movss xmm0, dword ptr [rsp + 0x60]"
CAMREG = "rdi"             # the camera object lives in rdi here

ASM = """
    hook:
        inc qword ptr [{s} + {S_STOP}]      # hit counter (debug)
        cmp dword ptr [{s} + {S_ENABLED}], 0
        je orig
        cmp dword ptr [{s} + {S_SCRIPTED}], 0
        jne orig
        cmp {CAM}, qword ptr [{s} + {S_CAM}]
        jne orig
        test dword ptr [{CAM} + 0x93C], 0x100   # game's gameplay flag: set = plain gameplay
        jne live
        mov rax, {gstate}             # flag clear: scripted moment or cinematic.  The game
        cmp dword ptr [rax], 1        # mode stays 1 for scripted gameplay (squeezing through
        jne orig                      # a gate) and is switched to 6 for cutscenes
    live:
        lea rdx, [{s} + {S_JOINT}]
        mov rdx, qword ptr [rdx]
        test rdx, rdx                 # 0 = no rig, leave the camera alone
        je orig
        push rax                      # per-frame log (diag): head joint, body anchor, tsc
        push rcx
        rdtsc
        shl rdx, 32
        or rdx, rax
        lea rcx, [{s} + {S_LOGI}]
        mov rax, qword ptr [rcx]
        inc qword ptr [rcx]
        and eax, {LOG_MASK}
        shl eax, 5
        lea rcx, [{s} + {LOG_OFF}]
        add rcx, rax
        mov qword ptr [rcx + 24], rdx
        lea rax, [{s} + {S_JOINT}]
        mov rax, qword ptr [rax]
        movss xmm2, dword ptr [rax + 12]
        movss dword ptr [rcx], xmm2
        movss xmm2, dword ptr [rax + 28]
        movss dword ptr [rcx + 4], xmm2
        movss xmm2, dword ptr [rax + 44]
        movss dword ptr [rcx + 8], xmm2
        movss xmm2, dword ptr [{CAM} + 0x8E0]
        movss dword ptr [rcx + 12], xmm2
        movss xmm2, dword ptr [{CAM} + 0x8E4]
        movss dword ptr [rcx + 16], xmm2
        movss xmm2, dword ptr [{CAM} + 0x8E8]
        movss dword ptr [rcx + 20], xmm2
        pop rcx
        pop rax
        # root lock: camera base = root now + (head - root) from the newest pose.
        # The pose palette refreshes every 3rd frame; the root moves every frame.
        # Free here (fov call after the return only takes xmm0): rax rcx rdx xmm1-5.
        lea rax, [{s} + {S_ROOT}]
        mov rax, qword ptr [rax]
        test rax, rax
        je usebase
        lea rdx, [{s} + {S_JOINT}]
        mov rdx, qword ptr [rdx]
        movss xmm1, dword ptr [rdx + 12]
        movss xmm2, dword ptr [rdx + 28]
        movss xmm3, dword ptr [rdx + 44]
        unpcklps xmm1, xmm2
        movlhps xmm1, xmm3
        movups xmm0, [rax + 48]
        # k = frames since the last pose update
        movss xmm3, dword ptr [{s} + {S_K}]
        addss xmm3, dword ptr [{s} + {S_ONE}]
        movss dword ptr [{s} + {S_K}], xmm3
        movups xmm5, [{s} + {S_HPREV}]
        movaps xmm4, xmm1
        cmpneqps xmm4, xmm5
        movmskps ecx, xmm4
        and ecx, 7
        je samepose
        movups [{s} + {S_HPREV}], xmm1
        # new pose: blend from wherever the offset is right now (no jump)
        cmp dword ptr [{s} + {S_FRESH}], 0
        je blendfrom
        movaps xmm2, xmm1
        subps xmm2, xmm0
        movups [{s} + {S_OFFA}], xmm2
        mov dword ptr [{s} + {S_FRESH}], 0
        jmp setperiod
    blendfrom:
        movss xmm5, xmm3
        divss xmm5, dword ptr [{s} + {S_N}]
        minss xmm5, dword ptr [{s} + {S_ONE}]
        shufps xmm5, xmm5, 0
        movups xmm2, [{s} + {S_ROFF}]
        movups xmm4, [{s} + {S_OFFA}]
        subps xmm2, xmm4
        mulps xmm2, xmm5
        addps xmm2, xmm4
        movups [{s} + {S_OFFA}], xmm2
    setperiod:
        movss xmm4, xmm3
        maxss xmm4, dword ptr [{s} + {S_NMIN}]
        minss xmm4, dword ptr [{s} + {S_NMAX}]
        movss dword ptr [{s} + {S_N}], xmm4
        xorps xmm3, xmm3
        movss dword ptr [{s} + {S_K}], xmm3
        movaps xmm2, xmm1
        subps xmm2, xmm0
        movups [{s} + {S_ROFF}], xmm2
    samepose:
        # offset = OFFA + (ROFF - OFFA) * min(k / N, 1): the 3-frame pose steps, smoothed
        movss xmm5, dword ptr [{s} + {S_K}]
        divss xmm5, dword ptr [{s} + {S_N}]
        minss xmm5, dword ptr [{s} + {S_ONE}]
        shufps xmm5, xmm5, 0
        movups xmm2, [{s} + {S_ROFF}]
        movups xmm4, [{s} + {S_OFFA}]
        subps xmm2, xmm4
        mulps xmm2, xmm5
        addps xmm2, xmm4
        addps xmm0, xmm2
        # lead: the pose data trails the drawn body; move ahead along the root's
        # per-frame velocity by S_LEADV frames (rax still -> root)
        movups xmm3, [{s} + {S_RPREV}]
        movups xmm4, [rax + 48]
        movups [{s} + {S_RPREV}], xmm4
        subps xmm4, xmm3
        mulps xmm4, [{s} + {S_LEADV}]
        addps xmm0, xmm4
        addps xmm0, [{s} + {S_W1}]
        lea rax, [{s} + {S_ROOTHITS}]
        inc qword ptr [rax]
        jmp havebase
    usebase:
        movups xmm0, [{s} + {S_BASE}]
    havebase:  # head pose extrapolated to now (~25 Hz joints)
        addps xmm0, [{s} + {S_UP}]
        movss xmm2, [{CAM} + 0xEE0]
        movss xmm3, [{CAM} + 0xEE4]
        unpcklps xmm2, xmm3
        movss xmm4, [{CAM} + 0xEE8]
        movlhps xmm2, xmm4
        mulps xmm2, [{s} + {S_ALONG}]
        addps xmm0, xmm2
        movss xmm2, [{CAM} + 0xEC0]
        movss xmm3, [{CAM} + 0xEC4]
        unpcklps xmm2, xmm3
        movss xmm4, [{CAM} + 0xEC8]
        movlhps xmm2, xmm4
        mulps xmm2, [{s} + {S_SIDE}]
        addps xmm0, xmm2
        movups [{CAM} + 0xEF0], xmm0
        inc qword ptr [{s} + {S_COUNT}]
        {STOLEN}
        cmp dword ptr [{s} + {S_FOVEN}], 0     # our fov only while first person is live
        je nofov
        movss xmm0, [{s} + {S_FOV}]
    nofov:
        mov r11, {ret}
        jmp r11
    orig:                             # off / cutscene / no head: the game's camera and fov
        {STOLEN}
        mov r11, {ret}
        jmp r11
"""

# Near clip.  FUN_1407322d0 sets the main view's near/far every frame
# (0x14073231C: movss [view+0x2C8], xmm0).  It takes near from [obj+0x900], and when
# that is negative - as it is in gameplay - falls back to the global default at
# GoWR.exe+0x253BDBC (0.1 m; far default 4000 follows it).  Verified in game: writing
# the global moves the main view's near plane within a frame and the game never
# rewrites it, so near clip is one float the tracker thread sets while first person
# is active and puts back otherwise.  No hook.
NEAR_GLOBAL = 0x253BDBC
NEAR_GAME = 0.1            # the game's own value
# An earlier build hooked the wrong function here; uninstall still removes it.
NEAR_SITE = 0x14053C4D7
NEAR_LEN = 5
NEAR_ORIG = bytes.fromhex("f20f104620")
VIEW_SLOT = 0x4032280      # -> main view (view 0); near at +0x2C8 is stored negated


def attach():
    pid = W.find_pid("GoWR.exe")
    if pid is None:
        sys.exit("GoWR.exe is not running - launch the game and load a save")
    p = W.Process(pid)
    cam = p.u64(p.base + CAM_SLOT)
    if not (0x10000 < cam < 0x7FFFFFFFFFFF):
        sys.exit("camera not found - load a save first (not the menu)")
    return p


def anchor(p):
    cam = p.u64(p.base + CAM_SLOT)
    return np.array(struct.unpack("<3f", p.read(cam + 0x8E0, 12)))


def in_gameplay(p):
    """First person may run: plain gameplay, or a scripted gameplay moment.

    cam+0x93C bit 0x100 is set in plain gameplay and clear for both scripted moments and
    cutscenes; the game mode at GAME_MODE stays 1 for the former and is 6 in cutscenes.
    """
    try:
        cam = p.u64(p.base + CAM_SLOT)
        return bool(p.u32(cam + 0x93C) & 0x100) or p.u32(p.base + GAME_MODE) == 1
    except OSError:
        return False


def build(cave, ret, gstate=0x1424C2900):
    src = ASM.format(s=cave, ret=ret, gstate=gstate,
                     CAM=CAMREG, STOLEN=HOOK_STOLEN,
                     S_ENABLED=S_ENABLED, S_COUNT=S_COUNT, S_STOP=S_STOP, S_UP=S_UP, S_CAM=S_CAM,
                     S_BASE=S_BASE,
                     S_ALONG=S_ALONG, S_SIDE=S_SIDE, S_FOV=S_FOV,
                     S_FOVEN=S_FOVEN, S_SCRIPTED=S_SCRIPTED, S_JOINT=S_JOINT,
                     S_LOGI=S_LOGI, LOG_OFF=LOG_OFF, LOG_MASK=LOG_N - 1,
                     S_ROOT=S_ROOT, S_ROOTHITS=S_ROOTHITS, S_HPREV=S_HPREV, S_ROFF=S_ROFF,
                     S_W1=S_W1, S_OFFA=S_OFFA, S_K=S_K, S_N=S_N, S_ONE=S_ONE,
                     S_NMIN=S_NMIN, S_NMAX=S_NMAX, S_FRESH=S_FRESH, S_RPREV=S_RPREV,
                     S_LEADV=S_LEADV)
    enc, err = KS.asm(src, addr=cave + CAVE_CODE)
    if enc is None:
        sys.exit("keystone: %s" % err)
    if len(enc) > LOG_OFF - CAVE_CODE:
        sys.exit("camera hook code too large (%d bytes)" % len(enc))
    return bytes(enc)


def check_code(blob, cave, base, at=CAVE_CODE):
    """Refuse to inject if any rip-relative operand misses the cave or module.

    keystone mis-encodes `mov r64,[rip+x]` by emitting the absolute address
    truncated to 32 bits, which faults inside the game.
    """
    import capstone
    md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    md.detail = True
    n = 0
    for ins in md.disasm(blob, cave + at):
        n += ins.size
        for op in ins.operands:
            if op.type == capstone.x86.X86_OP_MEM and op.mem.base == capstone.x86.X86_REG_RIP:
                tgt = ins.address + ins.size + op.mem.disp
                if not (cave <= tgt < cave + 0x1000 or base <= tgt < base + 0x69D6000):
                    sys.exit("refusing to inject: bad rip-relative target 0x%X" % tgt)
    if n != len(blob):
        sys.exit("refusing to inject: code does not disassemble cleanly")


class _TE(ctypes.Structure):
    _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ThreadID", w.DWORD),
                ("th32OwnerProcessID", w.DWORD), ("tpBasePri", ctypes.c_long),
                ("tpDeltaPri", ctypes.c_long), ("dwFlags", w.DWORD)]


def _cave_of(p, start):
    """If `start` is the first instruction of one of our caves, return the cave base.

    The first instruction is `cmp dword ptr [cave+S_STOP], 0`, which assembles to
    `83 3D <disp32> 00` with disp relative to `start+7`.  Checking that the operand
    lands exactly on cave+S_STOP identifies our thread without false positives; a
    start address outside the module alone matches every runtime/worker thread in
    the process, and redirecting STOP into those addresses corrupts the game.
    """
    try:
        b = p.read(start, 7)
    except OSError:
        return None
    if not (b[0] == 0x83 and b[1] == 0x3D and b[6] == 0x00):
        return None
    disp = struct.unpack("<i", b[2:6])[0]
    if start + 7 + disp != start - CAVE_CODE + S_STOP:
        return None
    return start - CAVE_CODE


def injected_threads(p):
    """Writer threads left behind by an earlier run: start address == cave+0x400."""
    k32 = W.k32
    k32.OpenThread.restype = ctypes.c_void_p
    k32.OpenThread.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    ntdll = ctypes.WinDLL("ntdll")
    snap = k32.CreateToolhelp32Snapshot(0x4, 0)
    t = _TE()
    t.dwSize = ctypes.sizeof(t)
    out = []
    ok = k32.Thread32First(snap, ctypes.byref(t))
    while ok:
        if t.th32OwnerProcessID == p.pid:
            h = k32.OpenThread(0x40, False, t.th32ThreadID)
            if h:
                buf, got = ctypes.c_void_p(0), w.ULONG(0)
                ntdll.NtQueryInformationThread(ctypes.c_void_p(h), 9, ctypes.byref(buf),
                                               ctypes.sizeof(buf), ctypes.byref(got))
                a = buf.value
                k32.CloseHandle(ctypes.c_void_p(h))
                cave = _cave_of(p, a) if a and not (p.base <= a < p.base + 0x69D6000) else None
                if cave is not None:
                    out.append(cave)
        ok = k32.Thread32Next(snap, ctypes.byref(t))
    k32.CloseHandle(snap)
    return out


def stop_writers(p):
    for cave in injected_threads(p):
        try:
            p.write(cave + S_STOP, struct.pack("<I", 1))
        except OSError:
            pass


def _protect(p, addr, size, prot):
    k32 = W.k32
    k32.VirtualProtectEx.restype = w.BOOL
    k32.VirtualProtectEx.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_size_t, w.DWORD,
                                     ctypes.POINTER(w.DWORD)]
    old = w.DWORD(0)
    if not k32.VirtualProtectEx(p.handle, ctypes.c_void_p(addr), size, prot, ctypes.byref(old)):
        raise OSError("VirtualProtectEx failed (err %d)" % ctypes.get_last_error())
    return old.value


def flush_code(p, addr, size):
    """The code we patch is executed constantly on another core: flush the uop/cache."""
    k32 = W.k32
    k32.FlushInstructionCache.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_size_t]
    k32.FlushInstructionCache(p.handle, ctypes.c_void_p(addr), size)


def _patch(p, site, data):
    prot = _protect(p, site, len(data), PAGE_RWX)
    try:
        p.write(site, data)
    finally:
        _protect(p, site, len(data), prot)
    flush_code(p, site, len(data))


def _unhook_near(p):
    """Put the near-clip instruction back if it is patched (original bytes are fixed)."""
    site = p.base + (NEAR_SITE - 0x140000000)
    try:
        if p.read(site, NEAR_LEN)[:1] == b"\xE9":
            _patch(p, site, NEAR_ORIG)
            return True
    except OSError:
        pass
    return False


def uninstall(p):
    """Put the original instructions back."""
    near = _unhook_near(p)
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        return near
    if st.get("pid") != p.pid:
        return near
    site = int(st.get("site") or (p.base + (HOOK_SITE - 0x140000000)))
    orig = bytes.fromhex(st["orig"]) if st.get("orig") else HOOK_ORIG
    try:
        if p.read(site, HOOK_LEN)[:1] != b"\xE9":
            return near
        _patch(p, site, orig)
    except OSError:
        return near
    return True


def install(p):
    """Hook the camera publish step and return the cave address.

    Everything else lives in this 4 KB block: enable flag, eye offsets, the head
    joint address.  The code runs on the game's own thread once per frame, right
    after the view matrix has been copied to the render camera, so the value it
    writes is the one that gets drawn.
    """
    site = p.base + (HOOK_SITE - 0x140000000)
    ret = p.base + (HOOK_RET - 0x140000000)
    orig = p.read(site, HOOK_LEN)
    if orig[:1] == b"\xE9":                  # our own hook from an earlier run
        uninstall(p)
        orig = p.read(site, HOOK_LEN)
    if orig[:1] == b"\xE9":                  # state lost: restore the known original
        prot = _protect(p, site, HOOK_LEN, PAGE_RWX)
        try:
            p.write(site, HOOK_ORIG)
        finally:
            _protect(p, site, HOOK_LEN, prot)
        flush_code(p, site, HOOK_LEN)
        orig = p.read(site, HOOK_LEN)
    if orig != HOOK_ORIG:
        sys.exit("unexpected code at hook site 0x%X: %s" % (site, orig.hex()))
    _unhook_near(p)            # never rewrite the cave while a hook still points into it

    st = {}
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        pass

    cave = 0
    if st.get("pid") == p.pid and st.get("cave"):   # reuse this run's cave
        try:
            p.read(int(st["cave"]) + CAVE_CODE, 4)
            cave = int(st["cave"])
        except OSError:
            cave = 0
    reused = bool(cave)
    if not cave:
        k32 = W.k32
        k32.VirtualAllocEx.restype = ctypes.c_void_p
        k32.VirtualAllocEx.argtypes = [w.HANDLE, ctypes.c_void_p, ctypes.c_size_t, w.DWORD, w.DWORD]
        # a rel32 jmp needs the cave within +-2 GB of the site
        deltas = [s * k * 0x1000000 for k in range(1, 0x66) for s in (1, -1)]
        for delta in deltas:
            hint = (site + delta) & ~0xFFFF
            if abs(hint - site) >= 0x70000000:
                continue
            c = k32.VirtualAllocEx(p.handle, ctypes.c_void_p(hint), 0x1000,
                                   MEM_COMMIT_RESERVE, PAGE_RWX)
            if c and abs(c - site) < 0x7F000000:
                cave = c
                break
    if not cave:
        sys.exit("VirtualAllocEx failed - no cave within reach of the hook")
    blob = build(cave, ret, p.base + GAME_MODE)
    check_code(blob, cave, p.base)
    p.write(cave + CAVE_CODE, blob)
    p.write(cave + S_ENABLED, struct.pack("<I", 0))
    p.write(cave + S_STOP, struct.pack("<I", 0))
    p.write(cave + S_COUNT, struct.pack("<Q", 0))
    p.write(cave + S_BASE, struct.pack("<4f", 0.0, 0.0, 0.0, 0.0))
    if not reused:                  # keep the eye offsets across restarts
        for off in (S_UP, S_ALONG, S_SIDE):
            p.write(cave + off, struct.pack("<4f", 0.0, 0.0, 0.0, 0.0))
        p.write(cave + S_FOV, struct.pack("<f", DEFAULT_FOV))
        p.write(cave + S_FOVEN, struct.pack("<I", 0))
    p.write(cave + S_HIDEN, struct.pack("<I", 0))
    p.write(cave + S_SCRIPTED, struct.pack("<I", 0))
    p.write(cave + S_JOINT, struct.pack("<Q", 0))
    p.write(cave + S_CAM, struct.pack("<Q", 0))
    p.write(cave + S_HRAD, struct.pack("<f", HIDE_RADIUS))
    p.write(cave + S_HIDELIST, struct.pack("<%dQ" % HIDE_SLOTS, *([0] * HIDE_SLOTS)))
    p.write(cave + S_NEAR, struct.pack("<fI", 0.0, 0))
    p.write(cave + S_NEARHITS, struct.pack("<QfIQ", 0, 0.0, 0, 0))
    p.write(cave + LOG_OFF, b"\0" * (LOG_N * LOG_SZ))
    p.write(cave + S_ROOT, struct.pack("<QQ", 0, 0))
    p.write(cave + S_HPREV, struct.pack("<4f", *([float("nan")] * 4)))
    p.write(cave + S_ROFF, struct.pack("<4f", 0.0, 0.0, 0.0, 0.0))
    p.write(cave + S_W1, struct.pack("<4f", 0.0, 0.0, 0.0, 1.0))
    p.write(cave + S_OFFA, struct.pack("<4f", 0.0, 0.0, 0.0, 0.0))
    p.write(cave + S_K, struct.pack("<5fI", 0.0, 3.0, 1.0, 1.0, 6.0, 1))
    p.write(cave + S_RPREV, struct.pack("<4f", 0.0, 0.0, 0.0, 1.0))
    p.write(cave + S_LEADV, struct.pack("<4f", RLEAD_DEFAULT, RLEAD_DEFAULT, RLEAD_DEFAULT, 0.0))

    target = cave + CAVE_CODE          # the code lives at cave+0x400, not cave+0
    patch = b"\xE9" + struct.pack("<i", target - (site + 5)) + b"\x90" * (HOOK_LEN - 5)
    if site + 5 + struct.unpack("<i", patch[1:5])[0] != target:
        sys.exit("hook patch out of range")
    _patch(p, site, patch)

    if st.get("pid") != p.pid:      # a cached palette is a heap address: dies with the process
        st.pop("palette", None), st.pop("nrec", None), st.pop("idx", None)
    st.update(cave=cave, pid=p.pid, site=site, orig=orig.hex())
    _save_state(st)
    return cave


def start_writer(p):
    """Old name kept so scripts do not break: the hook needs no thread."""
    return install(p)


# -------------------------------------------------------------------- rig ---
def find_rig(p, near, any_size=False, hint=0, stop_sizes=()):
    """Palette addresses: long runs of joint matrices near a point.

    any_size keeps every run instead of only character-sized ones, for finding the
    render palettes that also contain this skeleton.

    hint: an address near the last palette.  Measured: Kratos' and Atreus' palettes
    live in the same heap region all session, so with a hint the regions are searched
    nearest-first and the search stops at the first region that yields any hit (the
    caller falls back to a full search if those hits have no head).
    """
    hits = []
    regs = [(base, size, prot, state) for base, size, prot, state, _ in p.regions()
            if state == 0x1000 and prot in (0x04, 0x08, 0x40, 0x80) and size <= (96 << 20)]
    if hint:
        regs.sort(key=lambda r: (0 if r[0] <= hint < r[0] + r[1] else 1, abs(r[0] - hint)))
    else:                      # cold start: the few 32 MiB regions first (stable sort)
        regs.sort(key=lambda r: 0 if r[1] == PALETTE_REGION else 1)
    for base, size, prot, state in regs:
        if hint and hits:
            break
        if stop_sizes and any(n in stop_sizes and d < 5.0 for d, _, n in hits):
            break                  # a skeleton of a known size near the body: enough
        off = 0
        while off < size:
            n = min(32 << 20, size - off)
            # overlap so a rig straddling the chunk edge is not cut in two
            d = p.try_read(base + off, min(n + 0x10000, size - off))
            if d and len(d) >= STRIDE * MIN_RUN:
                a = np.frombuffer(d[: len(d) // 4 * 4], dtype=np.float32)
                cnt = len(a) // 12
                if cnt >= MIN_RUN:
                    m = a[: cnt * 12].reshape(cnt, 12)
                    ok = ((np.abs(np.linalg.norm(m[:, 0:3], axis=1) - 1) < 0.2) &
                          (np.abs(np.linalg.norm(m[:, 4:7], axis=1) - 1) < 0.2) &
                          (np.abs(np.linalg.norm(m[:, 8:11], axis=1) - 1) < 0.2) &
                          np.isfinite(m).all(axis=1))
                    idx = np.flatnonzero(ok)
                    if len(idx) >= MIN_RUN:
                        brk = np.flatnonzero(np.diff(idx) > 1)
                        starts = np.concatenate(([0], brk + 1))
                        ends = np.concatenate((brk, [len(idx) - 1]))
                        for s, e in zip(starts, ends):
                            run = idx[s:e + 1]
                            if any_size:
                                if len(run) < 100:
                                    continue
                            elif not (MIN_RUN <= len(run) <= MAX_JOINTS):
                                continue
                            tr = m[run][:, [3, 7, 11]]
                            ext = tr.max(axis=0) - tr.min(axis=0)
                            if not any_size and (ext.max() > 4.5 or ext.max() < 0.5):
                                # a character rig is bounded; scenery spans metres
                                continue
                            dmin = float(np.min(np.linalg.norm(tr - near, axis=1)))
                            if dmin < (5.0 if not any_size else RENDER_MATCH * 4):
                                hits.append((dmin, base + off + int(run[0]) * STRIDE, len(run)))
            off += n
    hits.sort()
    return [(addr, n) for _, addr, n in hits]


def bone(p, addr):
    f = struct.unpack("<12f", p.read(addr, STRIDE))
    return np.array([f[3], f[7], f[11]])


def is_joint(p, addr):
    """True if this address holds a joint record: three unit, perpendicular rows."""
    try:
        f = struct.unpack("<12f", p.read(addr, STRIDE))
    except OSError:
        return False
    r0, r1, r2 = np.array(f[0:3]), np.array(f[4:7]), np.array(f[8:11])
    if not (np.isfinite(f).all()):
        return False
    return (abs(np.linalg.norm(r0) - 1) < 0.2 and abs(np.linalg.norm(r1) - 1) < 0.2 and
            abs(np.linalg.norm(r2) - 1) < 0.2 and abs(float(r0 @ r1)) < 0.2)


def geometric_head(joints, near=None):
    """Topmost joint in a narrow vertical column above the body point.

    The palette a character lives in can span the whole scene (Atreus' rig sits
    inside a 1083-joint palette), so the palette mean is not the character - the
    old version picked a neck bone because of it.  The camera anchor
    (cam+0x8E0) is the player's body, and the head is directly above it.
    """
    ref = joints.mean(axis=0) if near is None else np.asarray(near, dtype=float)
    rel = joints - ref
    r = np.hypot(rel[:, 0], rel[:, 2])
    ok = (r < 0.30) & (rel[:, 1] > 0.10) & (rel[:, 1] < 1.10)
    if not ok.any():
        return None
    idx = np.flatnonzero(ok)
    return int(idx[np.argmax(joints[idx, 1])])


def plausible_head(head, joints):
    """A head sits above the middle of the rig and near its vertical axis.

    Catches a bone index that points at a foot or a prop when the rig belongs to a
    different character than the one the index was tuned on.
    """
    c = joints.mean(axis=0)
    rel = head - c
    return 0.20 < rel[1] < 1.8 and float(np.hypot(rel[0], rel[2])) < 0.8


class Rig(threading.Thread):
    """Finds the head bone once, then publishes where the camera should sit.

    The joint palette refreshes about 25 times a second (measured: 39-42 ms),
    while the body itself moves every frame.  Following the joint's world
    position therefore lags the character by up to a tick, and the lag grows
    with speed - at a sprint the eye ends up inside the skull.

    The renderer draws the pose with some delay behind the newest joint data;
    publishing the newest pose leads the picture by up to a tick (wobble),
    publishing a full tick behind lags it (the eye drifts into the skull at a
    sprint).  So publish the pose at (now - lead), interpolated between the last
    two samples, and leave the lead adjustable: 0 = newest pose, 1 = one tick
    behind.
    """

    def __init__(self, p, cave):
        super().__init__(daemon=True)
        self.p, self.cave = p, cave
        self.palette, self.idx = 0, HEAD_JOINT
        self.last_palette = 0          # survives refits: where to look first next time

        self.enabled, self.manual = True, False
        self.validated = False
        self.scripted = False
        self.scripted_since = 0.0
        self.nrec = MAX_JOINTS
        self.finding = None
        self.renders = []
        self.hide_at = 0.0
        self.lead_ticks = 0.0          # + / - on the numpad adjust this live
        self.eye = {"up": HEAD_UP, "along": HEAD_ALONG, "side": 0.0}
        self.fov_deg = DEFAULT_FOV
        self.fov_on = False
        self.near_m = NEAR_DEFAULT
        self._near_set = None
        self.rlead = RLEAD_DEFAULT        # frames; used while ROOT LOCK is on
        self.root_on = lambda: False
        self.char_key = None
        self.h_obs = 0.0               # tallest height seen for this body
        self.h_deadline = 0.0         # stop re-keying after the first seconds
        self.h_at = 0.0
        self.status = "searching"
        try:                          # only trust a rig cached by THIS game process
            st = json.load(open(STATE))
            self.lead_ticks = float(st.get("lead", self.lead_ticks))
            if st.get("pid") == p.pid:
                self.palette = int(st.get("palette", 0))
                self.nrec = int(st.get("nrec", MAX_JOINTS))
                self.idx = int(st.get("idx", HEAD_JOINT))
            else:
                self.palette = 0
        except (OSError, ValueError, TypeError):
            self.palette = 0

    def addr(self):
        return self.palette + self.idx * STRIDE

    # ---- per-character settings ------------------------------------------
    def apply_eye(self):
        up, along, side = self.eye["up"], self.eye["along"], self.eye["side"]
        self.p.write(self.cave + S_UP, struct.pack("<4f", 0.0, up, 0.0, 0.0))
        self.p.write(self.cave + S_ALONG, struct.pack("<4f", along, along, along, along))
        self.p.write(self.cave + S_SIDE, struct.pack("<4f", side, side, side, side))

    def apply_fov(self):
        self.p.write(self.cave + S_FOV, struct.pack("<f", fov_param(self.fov_deg)))
        self.p.write(self.cave + S_FOVEN, struct.pack("<I", 1 if self.fov_on else 0))

    def apply_rlead(self):
        v = self.rlead
        self.p.write(self.cave + S_LEADV, struct.pack("<4f", v, v, v, 0.0))

    def apply_near(self):
        """Set the game's near plane: ours while first person is live, else the game's."""
        live = (self.enabled and not self.scripted and self.validated and self.palette
                and self.near_m > 0 and not getattr(self, "closing", False))
        want = self.near_m if live else NEAR_GAME
        if want != self._near_set:
            try:
                self.p.write(self.p.base + NEAR_GLOBAL, struct.pack("<f", want))
                self._near_set = want
            except OSError:
                pass

    def restore_near(self):
        self._near_set = None
        try:
            self.p.write(self.p.base + NEAR_GLOBAL, struct.pack("<f", NEAR_GAME))
        except OSError:
            pass

    def cycle_near(self, down=False):
        """1 cm per press; past NEAR_MAX wraps to off (the game's plane), off -> NEAR_MIN."""
        if down:
            v = round(self.near_m - NEAR_STEP, 3)
            self.near_m = 0.0 if v < NEAR_MIN - 1e-4 else v
        elif self.near_m <= 0:
            self.near_m = NEAR_MIN
        else:
            v = round(self.near_m + NEAR_STEP, 3)
            self.near_m = 0.0 if v > NEAR_MAX + 1e-4 else v
        self.apply_near()

    def _height(self, joints, near):
        """Standing height from the joints that belong to the body.

        Joints within 35 cm of the body point are the character's own; wider
        radii pick up lamps and props and read 2.8 m for a 1.6 m boy.
        """
        rel = joints - near
        m = (np.hypot(rel[:, 0], rel[:, 2]) < 0.35) & (np.abs(rel[:, 1]) < 2.2)
        if int(m.sum()) < 20:
            return 0.0
        band = joints[m][:, 1]
        return float(band.max() - band.min())

    def signature(self, joints, near):
        """Key settings by height, remembering the tallest this body has been.

        A single sample can read short (mid-stride, crouched) and split the same
        character across two buckets, so keep the maximum seen.
        """
        h = max(self._height(joints, near), self.h_obs)
        self.h_obs = h
        if h <= 0.1:
            return None
        return "h%.1f" % (round(h / 0.2) * 0.2)

    def load_char(self):
        st = _state()
        c = st.get("chars", {}).get(self.char_key or "") or DEFAULT_CHARS.get(self.char_key or "")
        if c:
            for k in ("up", "along", "side"):
                if k in c:
                    self.eye[k] = float(c[k])
            self.fov_deg = float(c.get("fov", self.fov_deg))
            self.fov_on = bool(c.get("fov_on", self.fov_on))
            self.lead_ticks = float(c.get("lead", self.lead_ticks))
            self.near_m = float(c.get("near", NEAR_DEFAULT))
            self.rlead = float(c.get("rlead", RLEAD_DEFAULT))
            print("settings for %s: up %.3f along %.3f side %.3f fov %.0f%s lead %.1f near %s" % (
                self.char_key, self.eye["up"], self.eye["along"], self.eye["side"],
                self.fov_deg, "" if self.fov_on else " (off)", self.lead_ticks,
                "%.2f m" % self.near_m if self.near_m > 0 else "game"), flush=True)
        self.apply_eye()
        self.apply_fov()
        self.apply_near()
        self.apply_rlead()

    def save_char(self):
        st = _state()
        chars = st.setdefault("chars", {})
        chars[self.char_key or "default"] = dict(self.eye, fov=self.fov_deg,
                                                 fov_on=self.fov_on, lead=self.lead_ticks,
                                                 near=self.near_m, rlead=self.rlead)
        _save_state(st)

    def run(self):
        p = self.p
        p0, p1, t0, t1 = None, None, 0.0, 0.0
        while True:
            try:
                if not self.enabled:
                    self.publish(anchor(p))
                    time.sleep(0.05)
                    continue
                if not in_gameplay(p):
                    # cam+0x93C loses 0x100 for the whole cinematic: stop overriding so
                    # the game's own camera renders the cutscene, head and all
                    if not self.scripted:
                        self.scripted, self.scripted_since = True, time.time()
                        self.p.write(self.cave + S_SCRIPTED, struct.pack("<I", 1))
                        print("cutscene / scripted camera - first person suspended", flush=True)
                    self.publish(anchor(p))
                    time.sleep(0.05)
                    continue
                if self.scripted:
                    self.scripted = False
                    self.p.write(self.cave + S_SCRIPTED, struct.pack("<I", 0))
                    self.validated = False     # cutscenes can swap the character
                    print("first person resumed", flush=True)
                if not self.validated:
                    # search in the background so the camera keeps tracking the anchor
                    if self.finding is None or not self.finding.is_alive():
                        self.finding = threading.Thread(target=self._find_worker, daemon=True)
                        self.finding.start()
                    self.publish(anchor(p))
                    if not self.validated:
                        if self.status != "no rig found":
                            self.status = "no rig found"
                            print("rig not found yet - searching (camera on the body anchor)",
                                  flush=True)
                        self.publish(anchor(p))
                        time.sleep(0.5)
                        continue
                    print("head lock:", self.status, flush=True)
                h, now = bone(p, self.addr()), time.time()
                a = anchor(p)                      # frame-accurate body reference
                dist = float(np.linalg.norm(h - a))
                if dist > 6.0:                     # bone no longer matches the anchor: stale
                    p.write(self.cave + S_HIDEN, struct.pack("<I", 0))
                    self.palette, self.validated = 0, False
                    continue
                if dist > (SCRIPTED_OUT if self.scripted else SCRIPTED_IN):
                    # the game has taken the camera for a cutscene or scripted shot:
                    # stop overriding so it renders normally, head and all
                    if not self.scripted:
                        self.scripted, self.scripted_since = True, now
                        self.p.write(self.cave + S_SCRIPTED, struct.pack("<I", 1))
                        print("scripted camera - first person suspended", flush=True)
                    self.publish(anchor(p))
                    if now - self.scripted_since > 2.0:       # rig moved (character switch), refit
                        self.scripted, self.palette, self.validated = False, 0, False
                        self.p.write(self.cave + S_SCRIPTED, struct.pack("<I", 0))
                    time.sleep(0.02)
                    continue
                if self.scripted:
                    self.scripted = False
                    self.p.write(self.cave + S_SCRIPTED, struct.pack("<I", 0))
                    print("first person resumed", flush=True)
                if now < self.h_deadline and now - self.h_at > 0.5:
                    # the first sample can be short; watch the first seconds so
                    # the same character does not get two different settings
                    self.h_at = now
                    try:
                        m = np.frombuffer(p.read(self.palette, self.nrec * STRIDE),
                                          dtype=np.float32)
                        m = m[: self.nrec * 12].reshape(-1, 12)[:, [3, 7, 11]]
                        hgt = self._height(m, a)
                    except OSError:
                        hgt = 0.0
                    if hgt > self.h_obs + 0.05:
                        self.h_obs = hgt
                        key = "h%.1f" % (round(hgt / 0.2) * 0.2)
                        if key != self.char_key:
                            self.char_key = key
                            self.load_char()
                            print("character key %s" % key, flush=True)
                if p1 is None:
                    p0, p1, t0, t1 = h, h, now, now
                elif float(np.linalg.norm(h - p1)) > 1e-5:   # a new animation pose
                    p0, t0 = p1, t1
                    p1, t1 = h, now
                span = t1 - t0
                if span > 1e-3 and self.lead_ticks:
                    u = (now - self.lead_ticks * span - t0) / span
                    u = min(max(u, 0.0), 2.2)   # >1 = past the newest pose (lead < 0)
                    self.publish(p0 + (p1 - p0) * u)
                else:
                    self.publish(p1)
                if HIDE_ON and now - self.hide_at > 1.0:   # keep the hide list fresh
                    self.hide_head()
                time.sleep(0.002)
            except OSError:
                # the palette moved under us (character swap, level change). A dead
                # thread would freeze the camera on its last value, so refit instead.
                self.palette, self.validated = 0, False
                time.sleep(0.2)
            except Exception as e:
                print("tracker error:", repr(e), flush=True)
                time.sleep(0.5)

    def _find_worker(self):
        try:
            self.find()
            print("find: %s" % self.status, flush=True)
        except Exception as e:
            print("find error:", repr(e), flush=True)
        self.validated = bool(self.palette)

    def publish(self, pos):
        joint = self.addr() if self.validated and self.palette else 0
        try:                                  # the camera object can be replaced on load
            cam = self.p.u64(self.p.base + CAM_SLOT)
        except OSError:
            cam = 0
        self.p.write(self.cave + S_CAM, struct.pack("<Q", cam))
        self.p.write(self.cave + S_JOINT, struct.pack("<Q", joint))
        self.p.write(self.cave + S_BASE, struct.pack("<4f", pos[0], pos[1], pos[2], 1.0))
        self.apply_near()

    def find(self):
        try:
            near = anchor(self.p)
            if self.find_known(near, self.palette or self.last_palette):
                return
            if self.palette and is_joint(self.p, self.addr()):
                g = self.rehead(near)      # re-pick: scene palettes reshuffle
                if g is not None:
                    self._adopt(near)
                    self.status = "joint %d of %d @0x%X (cached)" % (
                        self.idx, self.nrec, self.palette)
                    st = _state()
                    st.update(palette=self.palette, nrec=self.nrec, idx=self.idx, pid=self.p.pid)
                    _save_state(st)
                    return
            hint = self.palette or self.last_palette
            self.palette = 0

            def candidates():
                if hint:                       # nearest the last palette, stop at first hits
                    yield from find_rig(self.p, near, hint=hint)
                yield from find_rig(self.p, near)   # only reached if those had no head

            for palette, nrec in candidates():
                near = anchor(self.p)          # the scan takes seconds; the player may walk
                try:
                    joints = np.frombuffer(self.p.read(palette, nrec * STRIDE),
                                           dtype=np.float32).reshape(-1, 12)[:, [3, 7, 11]]
                except OSError:
                    continue
                g = geometric_head(joints, near)
                if g is None or np.linalg.norm(joints[g] - near) >= MAX_DIST:
                    continue
                chosen = g
                head = joints[chosen]
                self.learn(nrec, chosen, joints)
                self.palette, self.nrec, self.idx = palette, nrec, chosen
                self.last_palette = palette
                self.h_obs = 0.0
                self.char_key = self.signature(joints, near)
                self.h_deadline = time.time() + 6.0
                self.load_char()
                lift = float(head[1] - joints.mean(axis=0)[1])
                self.status = ("joint %d of %d @0x%X (%.2f m from anchor, %.2f m "
                               "above rig centre)" % (self.idx, nrec, palette,
                                                      float(np.linalg.norm(head - near)), lift))
                st = _state()
                st.update(palette=palette, nrec=nrec, idx=chosen, pid=self.p.pid)
                _save_state(st)
                return
        except OSError:
            return
        self.status = "no rig found"

    def heads(self):
        h = dict(KNOWN_HEADS)
        h.update({int(k): int(v) for k, v in _state().get("heads", {}).items()})
        return h

    def learn(self, nrec, idx, joints):
        """Remember nrec -> idx when the geometric head is also the palette's top joint and
        the camera target is the body (plain gameplay)."""
        try:
            plain = bool(self.p.u32(self.p.u64(self.p.base + CAM_SLOT) + 0x93C) & 0x100)
        except OSError:
            return
        if not plain or int((joints[:, 1] > joints[idx, 1]).sum()) != 0:
            return
        if self.heads().get(nrec) == idx:
            return
        st = _state()
        st.setdefault("heads", {})[str(nrec)] = int(idx)
        _save_state(st)
        print("learned: %d-joint skeleton -> head bone %d" % (nrec, idx), flush=True)

    def find_known(self, near, hint):
        """Head by remembered index: instant, and independent of where the camera points."""
        known = self.heads()
        valid = []
        pals = (find_rig(self.p, near, hint=hint) if hint else
                find_rig(self.p, near, stop_sizes=set(known)))
        for palette, nrec in pals:
            idx = known.get(nrec)
            if idx is None or idx >= nrec:
                continue
            try:
                joints = np.frombuffer(self.p.read(palette, nrec * STRIDE),
                                       dtype=np.float32).reshape(-1, 12)[:, [3, 7, 11]]
            except OSError:
                continue
            head = joints[idx]
            rank = int((joints[:, 1] > head[1]).sum())
            off = float(np.hypot(*(head - near)[[0, 2]]))
            if rank >= HEAD_TOP_RANK or off >= HEAD_NEAR_ANCHOR or not np.isfinite(head).all():
                continue
            valid.append((off, palette, nrec, idx, joints))
        if not valid:
            return False
        off, palette, nrec, idx, joints = min(valid, key=lambda v: v[0])
        self.palette, self.nrec, self.idx = palette, nrec, idx
        self.last_palette = palette
        self.h_obs = 0.0
        self.char_key = self.signature(joints, near)
        self.h_deadline = time.time() + 6.0
        self.load_char()
        self.status = "joint %d of %d @0x%X (known head bone)" % (idx, nrec, palette)
        st = _state()
        st.update(palette=palette, nrec=nrec, idx=idx, pid=self.p.pid)
        _save_state(st)
        return True
        return False

    def _adopt(self, near):
        """Identify the character from the cached palette and load its settings."""
        try:
            m = np.frombuffer(self.p.read(self.palette, self.nrec * STRIDE), dtype=np.float32)
        except OSError:
            return
        m = m[: self.nrec * 12].reshape(-1, 12)
        self.h_obs = 0.0
        self.char_key = self.signature(m[:, [3, 7, 11]], near)
        self.h_deadline = time.time() + 6.0
        self.load_char()

    def rehead(self, near):
        """Re-pick the head joint from the cached palette."""
        try:
            m = np.frombuffer(self.p.read(self.palette, self.nrec * STRIDE), dtype=np.float32)
        except OSError:
            return None
        m = m[: self.nrec * 12].reshape(-1, 12)
        g = geometric_head(m[:, [3, 7, 11]], near)
        if g is None:
            return None
        self.idx = g
        return g

    def cluster(self, palette, nrec, idx):
        """Addresses of the bones sitting on the skull in one palette."""
        try:
            raw = self.p.read(palette, nrec * STRIDE)
        except OSError:
            return []
        m = np.frombuffer(raw, dtype=np.float32)[: nrec * 12].reshape(-1, 12)
        tr = m[:, [3, 7, 11]]
        rel = tr - tr[idx]
        d = np.linalg.norm(rel, axis=1)
        try:
            rad = struct.unpack("<f", self.p.read(self.cave + S_HRAD, 4))[0]
        except OSError:
            rad = HIDE_RADIUS
        return [palette + i * STRIDE for i in range(len(m))
                if d[i] < rad and rel[i, 1] > -0.30]

    def find_renders(self, head):
        """Palettes that skin the character: any that holds a joint at the head."""
        self.renders = []
        for palette, nrec in find_rig(self.p, head, any_size=True):
            try:
                m = np.frombuffer(self.p.read(palette, nrec * STRIDE), dtype=np.float32)
            except OSError:
                continue
            m = m[: nrec * 12].reshape(-1, 12)
            d = np.linalg.norm(m[:, [3, 7, 11]] - head, axis=1)
            i = int(np.argmin(d))
            if d[i] < RENDER_MATCH:
                self.renders.append((palette, nrec, i))

    def hide_head(self):
        """Collapse the skull cluster in every palette that draws the character.

        Zeroing a bone's basis pulls its vertices to the bone position instead of
        stretching the neck skin, as moving the bone away would.
        """
        if not self.palette:
            return
        try:
            head = bone(self.p, self.addr())
        except OSError:
            return
        addrs = self.cluster(self.palette, self.nrec, self.idx)
        for palette, nrec, idx in self.renders:
            addrs += self.cluster(palette, nrec, idx)
        addrs = addrs[:HIDE_SLOTS]
        sel = len(addrs)
        self.p.write(self.cave + S_HIDEN, struct.pack("<I", 0))     # stop, rewrite, restart
        self.p.write(self.cave + S_HIDELIST, struct.pack("<%dQ" % HIDE_SLOTS,
                                                         *(addrs + [0] * (HIDE_SLOTS - sel))))
        self.p.write(self.cave + S_HIDEN, struct.pack("<I", sel))
        self.hide_at = time.time()

    def step(self, delta):
        if not self.palette:
            return
        self.idx = max(0, min(MAX_JOINTS - 1, self.idx + delta))
        self.manual = True
        if self.palette:
            self.hide_head()


class RootLock(threading.Thread):
    """Find the player's per-frame root transform and hand it to the camera hook.

    Measured in game: the joint palette (the head) refreshes every 3rd frame, while
    dozens of upright 4x4 world transforms under the character refresh every frame
    and travel with him - the root the renderer moves the pose with.  With the root
    in the cave, the camera sits at root(now) + (head - root at the last pose update)
    and moves exactly as the drawn body does.  Until one is found and verified the
    camera keeps using the interpolated head.
    """

    SCAN_MAX_REGION = 64 << 20      # root copies live in ordinary <=64 MB heap regions

    def __init__(self, rig):
        super().__init__(daemon=True)
        self.rig, self.p, self.cave = rig, rig.p, rig.cave
        self.root = 0
        self.last_region = 0
        self.status = "searching"

    def set_root(self, addr):
        # clear first so the hook never mixes an old offset with a new root
        self.p.write(self.cave + S_ROOT, struct.pack("<Q", 0))
        if addr:
            self.p.write(self.cave + S_HPREV, struct.pack("<4f", *([float("nan")] * 4)))
            # restart the blend: the next pose is taken as is (S_FRESH), period 3 frames
            self.p.write(self.cave + S_K, struct.pack("<5fI", 0.0, 3.0, 1.0, 1.0, 6.0, 1))
            self.p.write(self.cave + S_RPREV, self.p.read(addr + 48, 16))
            self.p.write(self.cave + S_ROOT, struct.pack("<Q", addr))
        self.root = addr

    def _head(self):
        return bone(self.p, self.rig.addr())

    def _rootpos(self, addr):
        return np.array(struct.unpack("<3f", self.p.read(addr + 48, 12)))

    def regions(self):
        """Plain private read-write regions, nearest the character's pose data first.

        Measured: the root copies always sit in ordinary private PAGE_READWRITE heap
        (never in the write-combined GPU upload memory, which is ~60% of the candidates
        by size and slow to read) and close in address to the joint palette.  The region
        that held the last root is tried first of all.
        """
        ref = self.rig.palette or 0
        regs = [(base, size) for base, size, prot, state, typ in self.p.regions()
                if state == 0x1000 and typ == 0x20000 and prot == 0x04
                and size <= self.SCAN_MAX_REGION]
        regs.sort(key=lambda r: (0 if r[0] == self.last_region else 1, abs(r[0] - ref)))
        return regs

    def scan(self, regs, batch=256 << 20):
        """Upright 4x4 transforms (rows: right, up=(0,1,0), fwd, pos with w=1) under the head.

        Consumes regions from `regs` until some are found and at least `batch` bytes have
        been read since the first hit (so the copies around it come along), or regs ends.
        """
        p, out = self.p, []
        since_hit = None
        while regs:
            base, size = regs.pop(0)
            if not (self.rig.validated and self.rig.palette):
                return []
            try:
                head = self._head()
            except OSError:
                return []
            d = p.try_read(base, size)
            if not d or len(d) < 64:
                continue
            a = np.frombuffer(d[: len(d) // 16 * 16], dtype=np.float32).reshape(-1, 4)
            if len(a) < 4:
                continue
            up, pos = a[1:-2], a[3:]
            rel_y = pos[:, 1] - head[1]
            m = ((np.abs(up[:, 0]) < 1e-3) & (np.abs(up[:, 1] - 1) < 1e-3) &
                 (np.abs(up[:, 2]) < 1e-3) & (np.abs(pos[:, 3] - 1) < 1e-4) &
                 (np.hypot(pos[:, 0] - head[0], pos[:, 2] - head[2]) < 0.30) &
                 (rel_y > -2.45) & (rel_y < -0.95))     # Atreus 1.5 m, Kratos ~2 m
            for i in np.flatnonzero(m):
                r = a[i:i + 4]
                if abs(float(np.linalg.norm(r[0, :3])) - 1) < 1e-3 and abs(r[0, 3]) < 1e-3                         and abs(r[2, 3]) < 1e-3:
                    out.append(base + int(i) * 16)
            if out:
                since_hit = (since_hit or 0) + size
                if since_hit >= batch:
                    break
        return out

    def verify(self, cands, window=1.5):
        """Keep the ones that change every frame and travel with the head.  Needs movement."""
        p = self.p
        pages = sorted({a & ~0xFFF for a in cands} | {(a + 63) & ~0xFFF for a in cands})

        def snap():
            mem = {}
            for pg in pages:
                try:
                    mem[pg] = p.read(pg, 0x1000)
                except OSError:
                    pass
            return mem

        def raw(mem, a):
            pg = a & ~0xFFF
            if pg not in mem or pg + 0x1000 < a + 64 and pg + 0x1000 not in mem:
                return None
            b = mem[pg] + mem.get(pg + 0x1000, b"")
            return b[a - pg + 48:a - pg + 60]

        mem = snap()
        last = {a: raw(mem, a) for a in cands}
        first = dict(last)
        changes = {a: 0 for a in cands}
        f0 = struct.unpack("<Q", p.read(self.cave + S_LOGI, 8))[0]
        h0 = self._head()
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < window:
            mem = snap()
            for a in cands:
                v = raw(mem, a)
                if v is not None and v != last[a]:
                    changes[a] += 1
                    last[a] = v
        frames = struct.unpack("<Q", p.read(self.cave + S_LOGI, 8))[0] - f0
        h1 = self._head()
        travel = float(np.linalg.norm(h1 - h0))
        if travel < 0.4 or frames < 10:
            return None                          # not moving: cannot tell yet
        good = []
        for a in cands:
            if last[a] is None or first[a] is None:
                continue
            t = float(np.linalg.norm(np.subtract(struct.unpack("<3f", last[a]),
                                                 struct.unpack("<3f", first[a]))))
            if changes[a] >= 0.8 * frames and abs(t - travel) < 0.2 * travel + 0.05:
                good.append(a)
        return good

    def pick(self, good):
        """The position most copies agree on (the renderer's copies), lowest address."""
        groups = {}
        for a in good:
            try:
                k = tuple(np.round(self._rootpos(a), 3))
            except OSError:
                continue
            groups.setdefault(k, []).append(a)
        if not groups:
            return 0
        best = max(groups.values(), key=len)
        return min(best)

    def healthy(self):
        try:
            r, h = self._rootpos(self.root), self._head()
        except OSError:
            return False
        rel = h - r
        return float(np.hypot(rel[0], rel[2])) < 0.6 and 0.6 < rel[1] < 2.3

    def run(self):
        bad_since = None
        while True:
            try:
                rig = self.rig
                live = rig.validated and rig.palette and rig.enabled and not rig.scripted
                if not live:
                    if self.root:
                        self.set_root(0)
                        self.status = "searching"
                    time.sleep(0.5)
                    continue
                if self.root:
                    if self.healthy():
                        bad_since = None
                    elif bad_since is None:
                        bad_since = time.time()
                    elif time.time() - bad_since > 0.5:
                        self.set_root(0)
                        self.status = "searching"
                        print("root lock lost - back to head interpolation, searching again",
                              flush=True)
                    time.sleep(0.2)
                    continue
                t_scan = time.time()
                regs = self.regions()
                good, said = None, False
                while regs and not good and rig.validated:
                    cands = self.scan(regs)
                    if not cands:
                        break
                    if not said:
                        print("root: %d candidates after %.0f s - walk a few steps to lock on"
                              % (len(cands), time.time() - t_scan), flush=True)
                        said = True
                    good, t_end = None, time.time() + 90
                    while good is None and time.time() < t_end and rig.validated:
                        good = self.verify(cands)
                if not good:
                    time.sleep(3.0)
                    continue
                addr = self.pick(good)
                if addr and self.healthy_addr(addr):
                    self.set_root(addr)
                    for base, size, prot, state, typ in self.p.regions():
                        if base <= addr < base + size:
                            self.last_region = base
                            break
                    self.status = "root 0x%X (%d per-frame copies)" % (addr, len(good))
                    print("ROOT LOCK on: camera follows the body every frame | %s | lead %.1f "
                          "frames (+/- to adjust)" % (self.status, self.rig.rlead), flush=True)
            except OSError:
                if self.root:
                    self.set_root(0)
                time.sleep(1.0)
            except Exception as e:
                print("root error:", repr(e), flush=True)
                time.sleep(2.0)

    def healthy_addr(self, addr):
        old, self.root = self.root, addr
        ok = self.healthy()
        self.root = old
        return ok


def _state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def _save_state(st):
    """Write via a temp file + replace: a crash mid-write can never leave it empty."""
    tmp = STATE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE)
    except OSError:
        pass


def _migrate_state():
    """Old builds kept the settings in TEMP; fold those characters into the new file."""
    if os.path.exists(STATE):
        return
    st = {"chars": {}}
    for old in (os.path.join(os.environ.get("TEMP", ""), "gowr_fp.json"),
                os.path.join(os.environ.get("LOCALAPPDATA", ""), "Temp", "gowr_fp.json")):
        try:
            d = json.load(open(old))
        except (OSError, ValueError):
            continue
        st["chars"].update(d.get("chars", {}))
    if st["chars"]:
        _save_state(st)


def _runs(flags):
    """Lengths of the gaps between True entries (frames between changes)."""
    idx = [i for i, f in enumerate(flags) if f]
    return [b - a for a, b in zip(idx, idx[1:])]


def diag(p):
    """Measure where the jitter comes from.  Run while the mod is running.

    1. Frame log: the camera hook records, every frame, the tracked head joint and
       the body anchor.  Shows how many frames pass between pose updates.
    2. Sibling scan: every joint record in the whole process (write-combined GPU
       upload memory included, which the old scanner skipped) that sits on the
       head, with its update rate.  A copy that updates every frame is the pose
       the renderer draws.
    """
    st = _state()
    cave = int(st.get("cave") or 0)
    if st.get("pid") != p.pid or not cave:
        sys.exit("start the mod first (GoWR-FirstPerson.exe), then run diag in a second window")
    if not struct.unpack("<Q", p.read(cave + S_JOINT, 8))[0]:
        sys.exit("the mod has no head lock yet - wait for 'first person ON'")
    print("stand still for the first 3 s, then walk forward for 3 s", flush=True)

    # ---- 1. frame log ------------------------------------------------------
    seen = {}
    t_start = time.perf_counter()
    tsc_cal = []
    while time.perf_counter() - t_start < 6.0:
        raw = p.read(cave + S_LOGI, 8)
        li = struct.unpack("<Q", raw)[0]
        log = p.read(cave + LOG_OFF, LOG_N * LOG_SZ)
        now = time.perf_counter()
        for j in range(max(0, li - LOG_N + 2), li):      # skip the slot being written
            e = struct.unpack_from("<6fQ", log, (j % LOG_N) * LOG_SZ)
            seen[j] = (e[0:3], e[3:6], e[6])
        if li - 1 in seen and (not tsc_cal or li > tsc_cal[-1][2]):
            tsc_cal.append((now, seen[li - 1][2], li))   # only while frames advance
        time.sleep(0.1)
    if len(seen) < 20 or len(tsc_cal) < 2:
        sys.exit("frame log is empty - is first person ON?")
    # the game pauses while unfocused: calibrate on the longest run of advancing samples
    steps = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(tsc_cal, tsc_cal[1:])
             if b[0] > a[0] and b[2] - a[2] < 30]
    hz = float(np.median(steps)) if steps else 3e9
    ks = sorted(seen)
    rows = []
    for a, b in zip(ks, ks[1:]):
        if b != a + 1:
            continue
        (h0, a0, t0), (h1, a1, t1) = seen[a], seen[b]
        rows.append(((t1 - t0) / hz * 1000.0,
                     float(np.linalg.norm(np.subtract(h1, h0))) * 1000.0,
                     float(np.linalg.norm(np.subtract(a1, a0))) * 1000.0))
    dts = np.array([r[0] for r in rows])
    print("\n== frame log: %d consecutive frames, %.0f fps (frame time %.1f ms, max %.1f)" % (
        len(rows), 1000.0 / dts.mean(), dts.mean(), dts.max()))
    for name, col in (("head joint", 1), ("body anchor cam+0x8E0", 2)):
        ch = [r[col] > 0.01 for r in rows]
        gaps = _runs(ch)
        hist = {}
        for g in gaps:
            hist[g] = hist.get(g, 0) + 1
        print("%-22s changes on %3.0f%% of frames | frames between changes: %s" % (
            name, 100.0 * sum(ch) / len(ch),
            ", ".join("%d:%dx" % kv for kv in sorted(hist.items())) or "never"))
    print("first frames (dt ms | head moved mm | anchor moved mm):")
    for r in rows[:24]:
        print("   %5.1f | %6.2f | %6.2f" % r)

    # ---- 2. sibling scan ---------------------------------------------------
    joint = struct.unpack("<Q", p.read(cave + S_JOINT, 8))[0]
    head = bone(p, joint)
    print("\n== scanning the whole process for joint records on the head "
          "(stand still) ...", flush=True)
    t0 = time.perf_counter()
    hits = []
    nbytes = 0
    for base, size, prot, state, _ in p.regions():
        try:                       # the scan takes minutes: follow the head as it moves
            head = bone(p, joint)
        except OSError:
            pass
        if state != 0x1000 or (prot & 0x100) or (prot & 0xFF) not in (0x02, 0x04, 0x08, 0x20,
                                                                     0x40, 0x80):
            continue
        off = 0
        while off < size:
            n = min(16 << 20, size - off)
            d = p.try_read(base + off, n)
            off += n
            if not d or len(d) < 64:
                continue
            nbytes += len(d)
            a = np.frombuffer(d[: len(d) // 16 * 16], dtype=np.float32).reshape(-1, 4)
            if len(a) < 3:
                continue
            # record = 3 rows of 4 floats starting at any 16-byte boundary
            r0, r1, r2 = a[:-2], a[1:-1], a[2:]
            tx, ty, tz = r0[:, 3], r1[:, 3], r2[:, 3]
            near = ((np.abs(tx - head[0]) < 0.15) & (np.abs(ty - head[1]) < 0.15) &
                    (np.abs(tz - head[2]) < 0.15))
            if not near.any():
                continue
            cand = np.flatnonzero(near)
            for i in cand:
                rows3 = np.stack([r0[i, :3], r1[i, :3], r2[i, :3]])
                if not np.isfinite(rows3).all():
                    continue
                nr = np.linalg.norm(rows3, axis=1)
                if np.all(np.abs(nr - 1) < 0.05):
                    hits.append((base + off - n + int(i) * 16, prot, size))
    print("read %.0f MB in %.0f s, %d joint records within 15 cm of the head" % (
        nbytes / 1e6, time.perf_counter() - t0, len(hits)), flush=True)
    if not hits:
        return
    hits = hits[:60]
    if not any(h[0] == joint for h in hits):
        hits.insert(0, (joint, 0, 0))
    last = {}
    changes = {h[0]: 0 for h in hits}
    t0 = time.perf_counter()
    print("sampling them for 2 s (keep moving a little - walk in place or turn) ...", flush=True)
    while time.perf_counter() - t0 < 2.0:
        for h in hits:
            try:
                v = p.read(h[0] + 12, 36)
            except OSError:
                continue
            if h[0] in last and v != last[h[0]]:
                changes[h[0]] += 1
            last[h[0]] = v
    span = time.perf_counter() - t0
    print("%-16s %-8s %-6s %-9s %s" % ("address", "rate Hz", "prot", "region MB", "note"))
    for addr, prot, size in sorted(hits, key=lambda h: -changes[h[0]]):
        note = "<- tracked now" if addr == joint else ""
        print("0x%014X %7.1f  0x%-4X %8.1f  %s" % (addr, changes[addr] / span, prot,
                                                   size / 1e6, note))


def main():
    p = attach()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "remove":
        print("uninstalled" if uninstall(p) else "nothing to uninstall")
        p.write(p.base + NEAR_GLOBAL, struct.pack("<f", NEAR_GAME))
        print("near clip back to the game's %.2f m" % NEAR_GAME)
        return
    if cmd == "status":
        st = _state()
        cave = st.get("cave", 0)
        print("pid %d (game pid %d), cave 0x%X" % (st.get("pid", 0), p.pid, cave))
        if cave and st.get("pid") == p.pid:
            n = struct.unpack("<Q", p.read(cave + S_COUNT, 8))[0]
            time.sleep(1.0)
            print("enabled %d, writes %.0f/s" % (
                struct.unpack("<I", p.read(cave + S_ENABLED, 4))[0],
                struct.unpack("<Q", p.read(cave + S_COUNT, 8))[0] - n))
        return
    if cmd == "diag":
        diag(p)
        return

    _migrate_state()
    cave = install(p)
    rig = Rig(p, cave)
    rig.start()
    root = RootLock(rig)
    root.start()
    for _ in range(1200):
        if rig.validated:
            break
        time.sleep(0.1)

    def put(off, fmt, *v):
        p.write(cave + off, struct.pack(fmt, *v))

    on = True
    rig.apply_eye()                # per-character settings were loaded on find
    rig.apply_fov()
    rig.apply_near()
    put(S_ENABLED, "<I", 1)
    if rig.validated:
        print("first person ON | %s" % rig.status, flush=True)
    else:
        print("hook installed, but no rig found - still third person "
              "(walk around and it will lock on)", flush=True)
    time.sleep(1.0)
    n0 = struct.unpack("<Q", p.read(cave + S_COUNT, 8))[0]
    time.sleep(1.0)
    n1 = struct.unpack("<Q", p.read(cave + S_COUNT, 8))[0]
    print("hook firing %.0f x/s%s" % (n1 - n0, "" if rig.validated else " (no head yet)"),
          flush=True)
    v0 = p.u64(p.base + VIEW_SLOT)
    print("near clip: view %.3f m, ours %s (game default %.2f m)" % (
        -struct.unpack("<f", p.read(v0 + 0x2C8, 4))[0],
        "%.2f m" % rig.near_m if rig.near_m > 0 else "off", NEAR_GAME), flush=True)
    print("8/2 4/6 9/3 move | 5 reset | 0/. bone | 7/1 fov | * on/off | +/- lead | / near clip",
          flush=True)

    done = []

    def cleanup():
        """Restore the game.  Runs on Ctrl+C, normal exit, and closing the window."""
        if done:
            return
        done.append(1)
        rig.closing = True            # the tracker thread must not re-apply our near plane
        try:
            put(S_ROOT, "<Q", 0)
            put(S_ENABLED, "<I", 0)
            rig.restore_near()
            print("uninstalled" if uninstall(p) else "hook left in place (idle)", flush=True)
        except OSError:
            pass

    # Closing the console with X kills the process without running `finally`; Windows
    # gives a console-control handler ~5 s first, which is plenty to restore the code.
    @ctypes.WINFUNCTYPE(w.BOOL, w.DWORD)
    def _on_console(event):
        if event in (0, 1, 2, 5, 6):      # Ctrl+C, Ctrl+Break, close, logoff, shutdown
            cleanup()
        return False
    main._console_handler = _on_console   # keep a reference alive
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_on_console, True)
    try:
        while True:
            k = ctypes.windll.user32.GetAsyncKeyState
            step = STEP              # 0.05 for up/along
            sstep = STEP_SIDE        # 0.01 for side (centring needs the fine steps)
            if k(KEYS["toggle"]) & 1:
                on = not on
                put(S_ENABLED, "<I", 1 if on else 0)
                rig.enabled = on          # third person gets the game's near plane back
                rig.apply_near()
                print("first person", "ON" if on else "OFF", flush=True)
            if k(KEYS["reset"]) & 1:
                d = DEFAULT_CHARS.get(rig.char_key or "")
                if d:                   # this character's tuned defaults
                    rig.eye = {"up": d["up"], "along": d["along"], "side": d["side"]}
                    rig.fov_deg, rig.fov_on = d["fov"], d["fov_on"]
                    rig.near_m, rig.rlead = d["near"], d["rlead"]
                else:                   # unknown body: generic eye, the game's fov
                    rig.eye = {"up": HEAD_UP, "along": HEAD_ALONG, "side": 0.0}
                    rig.fov_deg, rig.fov_on = DEFAULT_FOV, False
                rig.apply_eye(); rig.apply_fov(); rig.apply_near(); rig.apply_rlead()
                rig.save_char()
                print("reset to %s defaults" % (rig.char_key if d else "generic"), flush=True)
            for key, sign in (("leadmore", 1), ("leadless", -1)):
                if not k(KEYS[key]) & 1:
                    continue
                if root.root:          # ROOT LOCK: frames ahead along the body's motion
                    rig.rlead = min(6.0, max(0.0, rig.rlead + sign * RLEAD_STEP))
                    rig.apply_rlead()
                    rig.save_char()
                    print("lead %.1f frames ahead (root lock)" % rig.rlead, flush=True)
                else:                  # head interpolation fallback
                    rig.lead_ticks = min(2.0, max(-1.2, rig.lead_ticks + sign * 0.1))
                    rig.save_char()
                    print("lead %.1f ticks" % rig.lead_ticks, flush=True)
            if k(KEYS["near"]) & 1:
                rig.cycle_near(down=bool(k(0x11) & 0x8000))   # Ctrl held = down
                rig.save_char()
                print("near clip %s" % ("%.2f m" % rig.near_m if rig.near_m > 0 else
                                        "off (game %.2f m)" % NEAR_GAME), flush=True)
            if k(KEYS["jprev"]) & 1:
                rig.step(-1)
                print("bone %d/%d" % (rig.idx, MAX_JOINTS - 1), flush=True)
            if k(KEYS["jnext"]) & 1:
                rig.step(1)
                print("bone %d/%d" % (rig.idx, MAX_JOINTS - 1), flush=True)
            if k(KEYS["up"]) & 1:
                rig.eye["up"] += step; rig.apply_eye(); rig.save_char()
                print("up %.3f" % rig.eye["up"], flush=True)
            if k(KEYS["down"]) & 1:
                rig.eye["up"] -= step; rig.apply_eye(); rig.save_char()
                print("up %.3f" % rig.eye["up"], flush=True)
            if k(KEYS["left"]) & 1:
                rig.eye["side"] -= sstep; rig.apply_eye(); rig.save_char()
                print("side %.3f" % rig.eye["side"], flush=True)
            if k(KEYS["right"]) & 1:
                rig.eye["side"] += sstep; rig.apply_eye(); rig.save_char()
                print("side %.3f" % rig.eye["side"], flush=True)
            if k(KEYS["fwd"]) & 1:
                rig.eye["along"] -= step; rig.apply_eye(); rig.save_char()
                print("along %.3f" % rig.eye["along"], flush=True)
            if k(KEYS["back"]) & 1:
                rig.eye["along"] += step; rig.apply_eye(); rig.save_char()
                print("along %.3f" % rig.eye["along"], flush=True)
            if k(KEYS["fovinc"]) & 1:
                rig.fov_deg = min(140.0, rig.fov_deg + FOV_STEP); rig.fov_on = True
                rig.apply_fov(); rig.save_char()
                print("fov %.0f deg" % rig.fov_deg, flush=True)
            if k(KEYS["fovdec"]) & 1:
                rig.fov_deg = max(50.0, rig.fov_deg - FOV_STEP); rig.fov_on = True
                rig.apply_fov(); rig.save_char()
                print("fov %.0f deg" % rig.fov_deg, flush=True)
            time.sleep(0.03)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()


if __name__ == "__main__":
    main()
