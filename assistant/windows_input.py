"""Short-lived physical takeover detection and interruptible synthetic input."""
import ctypes as c
from ctypes import wintypes as w
import math
import threading
import time

from .computer import Paused


def trajectory(start, end):
    """Minimum jerk timing, with a small lateral arc which vanishes at endpoints."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    distance = math.hypot(dx, dy)
    count = max(1, min(55, round(10 * math.log2(1 + distance / 36))))
    bend = min(14, distance * .035) / max(1, distance)
    for i in range(1, count + 1):
        t = i / count
        p = t ** 3 * (10 + t * (-15 + 6 * t))
        arc = 4 * p * (1 - p) * bend
        yield round(start[0] + dx * p - dy * arc), round(start[1] + dy * p + dx * arc)


class Mouse(c.Structure):
    _fields_ = [('dx', w.LONG), ('dy', w.LONG), ('data', w.DWORD), ('flags', w.DWORD),
                ('timestamp', w.DWORD), ('extra', c.c_size_t)]


class Key(c.Structure):
    _fields_ = [('vk', w.WORD), ('scan', w.WORD), ('flags', w.DWORD),
                ('timestamp', w.DWORD), ('extra', c.c_size_t)]


class Payload(c.Union):
    _fields_ = [('mouse', Mouse), ('key', Key)]


class Input(c.Structure):
    _fields_ = [('kind', w.DWORD), ('payload', Payload)]


class Takeover:
    """The hook only sets a flag, never logs events or suppresses physical input."""
    def __init__(self, guard):
        self.guard = guard
        self.user = c.WinDLL('user32', use_last_error=True)
        self.user.SendInput.argtypes = [w.UINT, c.POINTER(Input), c.c_int]
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.interrupted = threading.Event()
        self.thread = threading.Thread(target=self._watch, name='xiayuluo-takeover', daemon=True)

    def _watch(self):
        import win32api
        import win32gui
        user = self.user
        callback = c.WINFUNCTYPE(w.LPARAM, c.c_int, w.WPARAM, w.LPARAM)
        user.SetWindowsHookExW.argtypes = [c.c_int, callback, w.HINSTANCE, w.DWORD]
        user.SetWindowsHookExW.restype = w.HANDLE
        user.CallNextHookEx.argtypes = [w.HANDLE, c.c_int, w.WPARAM, w.LPARAM]
        user.CallNextHookEx.restype = w.LPARAM
        user.UnhookWindowsHookEx.argtypes = [w.HANDLE]

        @callback
        def observe(code, message, pointer):
            if code >= 0 and not c.cast(pointer, c.POINTER(Mouse)).contents.flags & 3:
                self.interrupted.set()
            return user.CallNextHookEx(None, code, message, pointer)

        win32gui.PeekMessage(0, 0, 0, 0)
        handle = user.SetWindowsHookExW(14, observe, win32api.GetModuleHandle(None), 0)
        if not handle:
            self.interrupted.set()
            self.ready.set()
            return
        try:
            self.ready.set()
            while not self.stop.is_set():
                if win32gui.PumpWaitingMessages() or user.GetAsyncKeyState(0x1B) & 0x8000:
                    self.interrupted.set()
                    break
                self.stop.wait(.006)
        finally:
            user.UnhookWindowsHookEx(handle)

    def __enter__(self):
        self.thread.start()
        if not self.ready.wait(2) or not self.thread.is_alive() or self.interrupted.is_set():
            self.close()
            raise Paused('无法安全监听鼠标接管或已接管，未开始操作。')
        return self

    def close(self):
        self.stop.set()
        self.thread.join(1)

    def __exit__(self, *args):
        self.close()

    def check(self):
        if self.interrupted.is_set() or not self.thread.is_alive():
            raise Paused('已检测到接管鼠标或 Esc，停止后续操作。')
        self.guard()

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while True:
            self.check()
            left = end - time.monotonic()
            if left <= 0:
                return
            self.interrupted.wait(min(.02, left))

    def send(self, *events):
        array = (Input * len(events))(*events)
        if self.user.SendInput(len(events), array, c.sizeof(Input)) != len(events):
            raise ValueError('Windows 拒绝了输入，未能核实操作结果。')

    @staticmethod
    def keyboard(vk, scan=0, flags=0):
        return Input(1, Payload(key=Key(vk, scan, flags)))

    def chord(self, first, second):
        self.check()
        # Windows samples the modifier state asynchronously while activating the
        # switcher. Hold Alt through Tab-up, and release every key on interruption.
        extended = 1 if first == 0x5B else 0
        self.send(self.keyboard(first, flags=extended))
        try:
            self.wait(.06)
            self.send(self.keyboard(second))
            try:
                self.wait(.085)
            finally:
                self.send(self.keyboard(second, flags=2))
            self.wait(.06)
        finally:
            self.send(self.keyboard(first, flags=extended | 2))

    def unicode(self, text, focused):
        for char in text:
            encoded = char.encode('utf-16-le')
            for i in range(0, len(encoded), 2):
                unit = int.from_bytes(encoded[i:i+2], 'little')
                self.check()
                if not focused():
                    raise Paused('输入目标已变化。')
                self.send(self.keyboard(0, unit, 4), self.keyboard(0, unit, 6))

    def move(self, end, driver):
        width, height = driver.size()
        start = tuple(driver.position())
        if not (0 <= end[0] < width and 0 <= end[1] < height and 0 <= start[0] < width and 0 <= start[1] < height):
            raise ValueError('起点和终点都须位于主屏幕。')
        driver.failSafeCheck()
        for x, y in trajectory(start, end):
            self.check()
            self.send(Input(0, Payload(mouse=Mouse((2*x+1)*32768//width, (2*y+1)*32768//height, 0, 0x8001))))
            self.wait(.009)
        driver.failSafeCheck()
        if tuple(driver.position()) != end:
            raise Paused('光标未停留在目标上。')

    @staticmethod
    def button(flags, data=0):
        return Input(0, Payload(mouse=Mouse(0, 0, data, flags)))

    def pointer(self, action, point, driver, recheck, scroll=0, destination=None):
        self.move(point, driver)
        recheck()
        self.check()
        if action == 'move':
            return
        if action == 'scroll':
            self.send(self.button(0x800, 120 * scroll))
            return
        if action == 'drag':
            self.send(self.button(2))
            try:
                self.move(destination, driver)
            finally:
                self.send(self.button(4))
            return
        down, up = (8, 16) if action == 'right_click' else (2, 4)
        for i in range(2 if action == 'double_click' else 1):
            if i:
                self.wait(.09)
                if tuple(driver.position()) != point:
                    raise Paused('双击目标已改变。')
            self.check()
            try:
                self.send(self.button(down))
            finally:
                self.send(self.button(up))
