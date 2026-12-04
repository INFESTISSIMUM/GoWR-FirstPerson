"""Minimal Windows helpers for poking at a running game (64-bit Python).

Nothing here is game specific: process memory RW, window lookup, screenshots,
keyboard/mouse injection, idle detection.
"""
import ctypes
import ctypes.wintypes as w
import struct
import time

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)

PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_VM_OPERATION = 0x0008
PROCESS_QUERY_INFORMATION = 0x0400

TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010

MAX_PATH = 260


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", w.DWORD),
        ("cntUsage", w.DWORD),
        ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", w.DWORD),
        ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", w.DWORD),
        ("szExeFile", w.WCHAR * MAX_PATH),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", w.DWORD),
        ("th32ModuleID", w.DWORD),
        ("th32ProcessID", w.DWORD),
        ("GlblcntUsage", w.DWORD),
        ("ProccntUsage", w.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", w.DWORD),
        ("hModule", ctypes.c_void_p),
        ("szModule", w.WCHAR * 256),
        ("szExePath", w.WCHAR * MAX_PATH),
    ]


def list_processes():
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.c_void_p(-1).value:
        raise OSError("CreateToolhelp32Snapshot failed")
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    out = []
    ok = k32.Process32FirstW(snap, ctypes.byref(entry))
    while ok:
        out.append((entry.th32ProcessID, entry.szExeFile))
        ok = k32.Process32NextW(snap, ctypes.byref(entry))
    k32.CloseHandle(snap)
    return out


def find_pid(exe_name):
    name = exe_name.lower()
    for pid, exe in list_processes():
        if exe.lower() == name:
            return pid
    return None


class Process:
    def __init__(self, pid):
        self.pid = pid
        self.handle = k32.OpenProcess(
            PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_VM_OPERATION | PROCESS_QUERY_INFORMATION,
            False,
            pid,
        )
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess failed")
        self.base = self.module_base()

    # --- modules -------------------------------------------------------
    def modules(self):
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, self.pid)
        if snap == ctypes.c_void_p(-1).value:
            raise OSError("module snapshot failed")
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        out = []
        ok = k32.Module32FirstW(snap, ctypes.byref(entry))
        while ok:
            out.append((entry.szModule, entry.modBaseAddr or 0, entry.modBaseSize))
            ok = k32.Module32NextW(snap, ctypes.byref(entry))
        k32.CloseHandle(snap)
        return out

    def module_base(self, name="GoWR.exe"):
        # Toolhelp snapshots can fail (or come back empty) while the game is
        # loading, so retry and sanity-check the result.
        for _ in range(10):
            try:
                mods = self.modules()
            except OSError:
                mods = []
            for mod, base, size in mods:
                if mod.lower() == name.lower() and 0x10000 < base < 0x7FFFFFFFFFFF:
                    return base
            for mod, base, size in mods:
                if 0x10000 < base < 0x7FFFFFFFFFFF:
                    return base
            time.sleep(0.2)
        raise OSError("could not resolve module base")

    # --- memory --------------------------------------------------------
    def read(self, addr, size):
        buf = ctypes.create_string_buffer(size)
        read = ctypes.c_size_t(0)
        if not k32.ReadProcessMemory(self.handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(read)):
            raise OSError(ctypes.get_last_error(), "ReadProcessMemory 0x%X" % addr)
        return buf.raw[: read.value]

    def write(self, addr, data):
        buf = ctypes.create_string_buffer(data, len(data))
        written = ctypes.c_size_t(0)
        if not k32.WriteProcessMemory(self.handle, ctypes.c_void_p(addr), buf, len(data), ctypes.byref(written)):
            raise OSError(ctypes.get_last_error(), "WriteProcessMemory 0x%X" % addr)
        return written.value

    def try_read(self, addr, size):
        try:
            return self.read(addr, size)
        except OSError:
            return None

    def u64(self, addr):
        return struct.unpack("<Q", self.read(addr, 8))[0]

    def u32(self, addr):
        return struct.unpack("<I", self.read(addr, 4))[0]

    def i32(self, addr):
        return struct.unpack("<i", self.read(addr, 4))[0]

    def f32(self, addr):
        return struct.unpack("<f", self.read(addr, 4))[0]

    def vec3(self, addr):
        return struct.unpack("<3f", self.read(addr, 12))

    def vec4(self, addr):
        return struct.unpack("<4f", self.read(addr, 16))

    def f32s(self, addr, count):
        return struct.unpack("<%df" % count, self.read(addr, 4 * count))

    def write_f32(self, addr, value):
        self.write(addr, struct.pack("<f", value))

    def write_vec3(self, addr, v):
        self.write(addr, struct.pack("<3f", *v))

    # --- virtual memory regions (for scanners) -------------------------
    def regions(self):
        """Yield (base, size, protect, state, type) for committed regions."""
        class MBI(ctypes.Structure):
            _fields_ = [
                ("BaseAddress", ctypes.c_void_p),
                ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", w.DWORD),
                ("PartitionId", w.WORD),
                ("__pad", w.WORD),  # keep 8-byte alignment
                ("RegionSize", ctypes.c_size_t),
                ("State", w.DWORD),
                ("Protect", w.DWORD),
                ("Type", w.DWORD),
            ]

        addr = 0x10000
        mbi = MBI()
        mbi.PartitionId = 0
        while addr < 0x7FFFFFFF0000:
            if not k32.VirtualQueryEx(self.handle, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            yield (mbi.BaseAddress or 0, mbi.RegionSize, mbi.Protect, mbi.State, mbi.Type)
            nxt = (mbi.BaseAddress or 0) + mbi.RegionSize
            if nxt <= addr:
                break
            addr = nxt


# --- screen / window ---------------------------------------------------
def find_window(pid, timeout=60.0):
    """Main visible top-level window owned by pid."""
    found = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

    def cb(hwnd, _):
        p = w.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and u32.IsWindowVisible(hwnd):
            rect = w.RECT()
            u32.GetClientRect(hwnd, ctypes.byref(rect))
            if rect.right - rect.left > 320 and rect.bottom - rect.top > 200:
                found.append(hwnd)
        return True

    t0 = time.time()
    while time.time() - t0 < timeout:
        found.clear()
        u32.EnumWindows(WNDENUMPROC(cb), 0)
        if found:
            # prefer the biggest client area
            best = max(found, key=lambda h: _client_size(h)[0] * _client_size(h)[1])
            return best
        time.sleep(0.5)
    return None


def _client_size(hwnd):
    r = w.RECT()
    u32.GetClientRect(hwnd, ctypes.byref(r))
    return r.right - r.left, r.bottom - r.top


def window_title(hwnd):
    n = u32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    u32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def client_origin(hwnd):
    r = w.RECT()
    u32.GetClientRect(hwnd, ctypes.byref(r))
    pt = w.POINT(0, 0)
    u32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y, r.right - r.left, r.bottom - r.top


def focus(hwnd):
    u32.ShowWindow(hwnd, 9)  # SW_RESTORE
    u32.SetForegroundWindow(hwnd)
    time.sleep(0.2)


# --- screenshots -------------------------------------------------------
def shot(hwnd, path, crop_scale=1.0):
    """Grab the window's client area via PrintWindow (works for DX windows)."""
    from PIL import Image
    import io

    x, y, cw, ch = client_origin(hwnd)
    gdi = ctypes.WinDLL("gdi32")
    hdc_screen = u32.GetDC(0)
    hdc = gdi.CreateCompatibleDC(hdc_screen)
    bmp = gdi.CreateCompatibleBitmap(hdc_screen, cw, ch)
    gdi.SelectObject(hdc, bmp)

    # PW_RENDERFULLCONTENT = 2 renders flip-model swapchains
    ok = u32.PrintWindow(hwnd, hdc, 2)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", w.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
            ("biPlanes", w.WORD), ("biBitCount", w.WORD), ("biCompression", w.DWORD),
            ("biSizeImage", w.DWORD), ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", w.DWORD), ("biClrImportant", w.DWORD),
        ]

    bi = BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(bi)
    bi.biWidth = cw
    bi.biHeight = -ch  # top-down
    bi.biPlanes = 1
    bi.biBitCount = 32
    buf = ctypes.create_string_buffer(cw * ch * 4)
    got = gdi.GetDIBits(hdc, bmp, 0, ch, buf, ctypes.byref(bi), 0)
    img = Image.frombuffer("RGBA", (cw, ch), buf, "raw", "BGRA", 0, 1).convert("RGB")
    if crop_scale != 1.0:
        img = img.resize((int(cw * crop_scale), int(ch * crop_scale)), Image.LANCZOS)
    img.save(path)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(hdc)
    u32.ReleaseDC(0, hdc_screen)
    return ok, img


def screen_shot(path, bbox=None):
    from PIL import ImageGrab
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    img.save(path)
    return img


# --- input -------------------------------------------------------------
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", w.DWORD),
                ("dwFlags", w.DWORD), ("time", w.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", w.WORD), ("wScan", w.WORD), ("dwFlags", w.DWORD), ("time", w.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]


class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("u", _INPUTunion)]


def _send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    u32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def key(vk, up=False):
    ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP if up else 0, time=0, dwExtraInfo=None)
    _send(INPUT(type=INPUT_KEYBOARD, u=_INPUTunion(ki=ki)))


def tap(vk, ms=60):
    key(vk)
    time.sleep(ms / 1000.0)
    key(vk, up=True)


def mouse_move_rel(dx, dy):
    mi = MOUSEINPUT(dx=int(dx), dy=int(dy), mouseData=0, dwFlags=MOUSEEVENTF_MOVE, time=0, dwExtraInfo=None)
    _send(INPUT(type=INPUT_MOUSE, u=_INPUTunion(mi=mi)))


def click_at(screen_x, screen_y, right=False):
    u32.SetCursorPos(int(screen_x), int(screen_y))
    time.sleep(0.05)
    down = MOUSEEVENTF_RIGHTDOWN if right else MOUSEEVENTF_LEFTDOWN
    up = MOUSEEVENTF_RIGHTUP if right else MOUSEEVENTF_LEFTUP
    mi = MOUSEINPUT(0, 0, 0, down, 0, None)
    _send(INPUT(type=INPUT_MOUSE, u=_INPUTunion(mi=mi)))
    time.sleep(0.05)
    mi = MOUSEINPUT(0, 0, 0, up, 0, None)
    _send(INPUT(type=INPUT_MOUSE, u=_INPUTunion(mi=mi)))


# --- misc --------------------------------------------------------------
def idle_seconds():
    class LII(ctypes.Structure):
        _fields_ = [("cbSize", w.UINT), ("dwTime", w.DWORD)]

    k32.GetTickCount64.restype = ctypes.c_ulonglong
    info = LII()
    info.cbSize = ctypes.sizeof(info)
    u32.GetLastInputInfo(ctypes.byref(info))
    return (k32.GetTickCount64() - info.dwTime) / 1000.0
