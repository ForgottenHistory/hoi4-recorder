"""Drive the running game's input deterministically: bring its window to the front, place the pointer, turn the
wheel, press and hold keys, drag with a mouse button. Through SendInput, as a player's hardware would (the game
reads raw input, so window messages alone don't reach it). Windows only.

Used by tools/camera_probe.py to put the map camera through a fixed routine.
"""
import ctypes
import ctypes.wintypes as W
import time

u32 = ctypes.WinDLL("user32", use_last_error=True)

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE = 0x0001, 0x8000
MOUSEEVENTF_WHEEL = 0x0800
BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}
KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE, KEYEVENTF_EXTENDEDKEY = 0x0002, 0x0008, 0x0001
WHEEL_DELTA = 120

# scan codes (set 1); arrows are extended keys
KEYS = {"left": (0x4B, True), "right": (0x4D, True), "up": (0x48, True), "down": (0x50, True),
        "w": (0x11, False), "a": (0x1E, False), "s": (0x1F, False), "d": (0x20, False),
        "pageup": (0x49, True), "pagedown": (0x51, True), "home": (0x47, True), "end": (0x4F, True),
        "space": (0x39, False), "escape": (0x01, False)}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD), ("dwFlags", W.DWORD),
                ("time", W.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD), ("time", W.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", W.DWORD), ("u", _U)]


def _send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    n = u32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if n != len(inputs):
        raise OSError(ctypes.get_last_error(), "SendInput blocked (another window has the focus, or UIPI)")


def _mouse(flags, data=0, dx=0, dy=0):
    i = INPUT(type=INPUT_MOUSE)
    i.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return i


def _key(name, up):
    scan, ext = KEYS[name]
    i = INPUT(type=INPUT_KEYBOARD)
    i.u.ki = KEYBDINPUT(0, scan, KEYEVENTF_SCANCODE | (KEYEVENTF_EXTENDEDKEY if ext else 0) | (KEYEVENTF_KEYUP if up else 0), 0, 0)
    return i


class GameWindow:
    """The game's main window (the largest visible top-level window of the process)."""

    def __init__(self, pid):
        self.pid = pid
        found = []

        @ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        def cb(hwnd, _):
            p = W.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
            if p.value == pid and u32.IsWindowVisible(hwnd):
                r = W.RECT()
                u32.GetClientRect(hwnd, ctypes.byref(r))
                found.append((r.right * r.bottom, hwnd))
            return True

        u32.EnumWindows(cb, 0)
        if not found:
            raise RuntimeError("no visible window of the game")
        self.hwnd = max(found)[1]

    def client_rect(self):
        """(left, top, width, height) of the client area in screen px."""
        r = W.RECT()
        u32.GetClientRect(self.hwnd, ctypes.byref(r))
        pt = W.POINT(0, 0)
        u32.ClientToScreen(self.hwnd, ctypes.byref(pt))
        return pt.x, pt.y, r.right, r.bottom

    def focus(self):
        """Bring the window to the front (a background process may only do so right after an input of its own:
        a harmless Alt tap first)."""
        if u32.GetForegroundWindow() == self.hwnd:
            return
        u32.keybd_event(0x12, 0, 0, 0)
        u32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
        u32.ShowWindow(self.hwnd, 9)  # SW_RESTORE
        u32.SetForegroundWindow(self.hwnd)
        time.sleep(0.3)
        if u32.GetForegroundWindow() != self.hwnd:
            raise RuntimeError("could not bring the game window to the front")

    def point(self, fx, fy):
        """Put the pointer at a fraction of the client area (0..1, from the top left)."""
        x, y, w, h = self.client_rect()
        u32.SetCursorPos(int(x + fx * (w - 1)), int(y + fy * (h - 1)))

    def wheel(self, notches, gap=0.0):
        """Turn the wheel: positive = away from the player (HOI4: zoom in). One notch per event, gap s apart."""
        step = WHEEL_DELTA if notches > 0 else -WHEEL_DELTA
        for _ in range(abs(notches)):
            _send(_mouse(MOUSEEVENTF_WHEEL, step))
            if gap:
                time.sleep(gap)

    def hold(self, key, seconds):
        _send(_key(key, False))
        time.sleep(seconds)
        _send(_key(key, True))

    def drag(self, button, frm, to, seconds, steps=60):
        """Hold a mouse button and move the pointer from frm to to (client fractions) evenly over seconds."""
        down, up = BUTTONS[button]
        self.point(*frm)
        time.sleep(0.05)
        _send(_mouse(down))
        for i in range(1, steps + 1):
            t = i / steps
            self.point(frm[0] + (to[0] - frm[0]) * t, frm[1] + (to[1] - frm[1]) * t)
            time.sleep(seconds / steps)
        _send(_mouse(up))
