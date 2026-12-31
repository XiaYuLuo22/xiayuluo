"""Learn the Windows buttons selected by physical mouse input."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import stat
import sys
from tempfile import NamedTemporaryFile
from threading import Event, RLock, Thread
import time

from .computer import CONFIRM, PRIVATE


@dataclass(frozen=True)
class Button:
    label: str
    identity: str
    x: int
    y: int
    app: str = ''
    zone: int = 4


def requested_label(text):
    match = re.fullmatch(r'(?:(?:请|帮我|用鼠标|麻烦)[，,\s]*)*(?:点击|单击|点一下)\s*'
                         r'(?:屏幕上的|当前窗口的)?(.{1,68}?)[。！!\s]*', text.strip())
    if match is None:
        return ''
    return match[1].strip(' 「」“”"').removesuffix('按钮').strip(' 「」“”"')


def _write(path, data):
    temporary = None
    try:
        with NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                prefix='.mouse-learning-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class WindowsButtons:
    """Expose only ordinary push buttons on the current foreground window."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        import win32api
        import win32gui
        import win32process
        import pywintypes

        self.api, self.gui, self.process = win32api, win32gui, win32process
        self.errors = (OSError, ValueError, pywintypes.error)
        self.c, self.w = ctypes, wintypes
        self.send = ctypes.windll.user32.SendMessageTimeoutW
        self.send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                              wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
        self.send.restype = wintypes.LPARAM

    def _button(self, handle, foreground, requested=None):
        gui = self.gui
        try:
            if (not handle or handle == foreground or gui.GetAncestor(handle, 2) != foreground
                    or gui.GetClassName(handle) != 'Button' or not gui.IsWindowVisible(handle)
                    or not gui.IsWindowEnabled(handle) or (gui.GetWindowLong(handle, -16) & 15) not in (0, 1)):
                return None
            _, pid = self.process.GetWindowThreadProcessId(foreground)
            control_id = gui.GetDlgCtrlID(handle)
            if pid == os.getpid() or control_id <= 0:
                return None
            buffer = self.c.create_unicode_buffer(96)
            length = self.c.c_size_t()
            if not self.send(handle, 0x000d, len(buffer), self.c.addressof(buffer), 0x0003, 40,
                             self.c.byref(length)) or not 0 < length.value < len(buffer) - 1:
                return None
            label = buffer.value.replace('&', '').strip().removesuffix('按钮').strip()
            if not label or len(label) > 64 or (requested is not None and label != requested):
                return None
            left, top, right, bottom = gui.GetWindowRect(handle)
            x, y = (left + right) // 2, (top + bottom) // 2
            if left >= right or top >= bottom or gui.WindowFromPoint((x, y)) != handle:
                return None
            process_handle = self.api.OpenProcess(0x1010, False, pid)
            try:
                executable = self.process.GetModuleFileNameEx(process_handle, 0).casefold()
            finally:
                process_handle.Close()
            window = gui.GetWindowText(foreground)[:256]
            if PRIVATE.search(window + ' ' + executable + ' ' + label):
                return None
            # Refuse standard password edits even if the dialog title is innocuous.
            edits = []
            gui.EnumChildWindows(foreground, lambda child, _: edits.append(child) or True, None)
            if any(gui.GetClassName(child).casefold() == 'edit' and gui.GetWindowLong(child, -16) & 0x20
                   for child in edits):
                return None
            identity = (executable, gui.GetClassName(foreground), window, str(control_id), label)
            key = sha256('\0'.join(identity).encode()).hexdigest()
            a, b, r, d = gui.GetWindowRect(foreground)
            if not (a <= x < r and b <= y < d):
                return None
            zone = ((y-b)*3//(d-b))*3 + (x-a)*3//(r-a)
            return Button(label, key, x, y, sha256(executable.encode()).hexdigest()[:16], zone)
        except self.errors:
            return None

    def observe(self, point, foreground):
        try:
            if foreground and foreground == self.gui.GetForegroundWindow():
                button = self._button(self.gui.WindowFromPoint(point), foreground)
                if foreground == self.gui.GetForegroundWindow():
                    return button
        except self.errors:
            pass

    def _target_window(self):
        gui = self.gui
        foreground = gui.GetForegroundWindow()
        if not foreground or self.process.GetWindowThreadProcessId(foreground)[1] != os.getpid():
            return foreground
        handle = foreground
        for _ in range(32):
            handle = gui.GetWindow(handle, 2)  # GW_HWNDNEXT
            if not handle:
                break
            if (gui.IsWindowVisible(handle) and not gui.IsIconic(handle)
                    and not gui.GetWindowLong(handle, -20) & 0x08000080  # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
                    and self.process.GetWindowThreadProcessId(handle)[1] != os.getpid()):
                return handle
        return None

    def find(self, label):
        matches = self.candidates(label)
        return matches[0] if matches and len(matches) == 1 else None

    def candidates(self, label):
        children = []
        try:
            root = self._target_window()
            if not root:
                return None
            self.gui.EnumChildWindows(root, lambda handle, _: children.append(handle) or True, None)
        except self.errors:
            return None
        if len(children) > 256:
            return None
        matches = []
        deadline = time.monotonic() + .3
        for handle in children:
            if time.monotonic() >= deadline:
                return None
            button = self._button(handle, root, requested=label)
            if button is not None:
                matches.append(button)
        try:
            return matches if self._target_window() == root else None
        except self.errors:
            return None

    def watch(self, events, stop, ready):
        """Send physical left-button events to the worker without I/O in the hook."""
        c, w = self.c, self.w
        user32 = c.windll.user32
        callback_type = c.WINFUNCTYPE(w.LPARAM, c.c_int, w.WPARAM, w.LPARAM)
        user32.SetWindowsHookExW.argtypes = [c.c_int, callback_type, w.HINSTANCE, w.DWORD]
        user32.SetWindowsHookExW.restype = w.HANDLE
        user32.CallNextHookEx.argtypes = [w.HANDLE, c.c_int, w.WPARAM, w.LPARAM]
        user32.CallNextHookEx.restype = w.LPARAM
        user32.UnhookWindowsHookEx.argtypes = [w.HANDLE]

        class MouseEvent(c.Structure):
            _fields_ = [('point', w.POINT), ('data', w.DWORD), ('flags', w.DWORD),
                        ('timestamp', w.DWORD), ('extra', c.c_size_t)]

        @callback_type
        def callback(code, message, pointer):
            if code >= 0 and message == 0x0201 and not stop.is_set():
                event = c.cast(pointer, c.POINTER(MouseEvent)).contents
                if not event.flags & 3:
                    try:
                        events.put_nowait(((event.point.x, event.point.y), self.gui.GetForegroundWindow()))
                    except (Full, *self.errors):
                        pass
            return user32.CallNextHookEx(None, code, message, pointer)

        self.gui.PeekMessage(0, 0, 0, 0)
        hook = user32.SetWindowsHookExW(14, callback, self.api.GetModuleHandle(None), 0)
        if not hook:
            raise OSError('Windows could not start the mouse observer.')
        try:
            ready(self.api.GetCurrentThreadId())
            if not stop.is_set():
                self.gui.PumpMessages()
        finally:
            user32.UnhookWindowsHookEx(hook)

    def quit(self, thread_id):
        self.c.windll.user32.PostThreadMessageW(thread_id, 0x0012, 0, 0)


class MouseLearning:
    """Store bounded counts for demonstrated targets in the protected training directory."""
    def __init__(self, data_dir, training, *, platform=None, source=WindowsButtons):
        self.preference = Path(data_dir) / 'mouse-learning.json'
        self.data = training.root / 'models' / 'mouse-buttons.json'
        self.training = training
        self.available = (platform or sys.platform) == 'win32'
        self.source_factory = source
        self.lock = RLock()
        self.enabled = False
        self.routes = self.data.with_name('mouse-routes.json')
        self.details = {}
        self.last = None
        self.message = ''
        self.counts = {}
        self.loaded = False
        self.source = None
        self.stop = Event()
        self.stop.set()
        self.hook = self.worker = None
        self.hook_id = None
        try:
            settings = self._read(self.preference, 128)
            if settings is not None:
                if set(settings) != {'enabled'} or type(settings['enabled']) is not bool:
                    raise ValueError()
                self.enabled = settings['enabled']
        except (OSError, ValueError, TypeError):
            self.enabled = False
            self.message = '鼠标学习设置无法读取，请重新选择。'

    @staticmethod
    def _read(path, limit):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Expected a regular file.')
            with path.open('rb') as stream:
                raw = stream.read(limit + 1)
        except FileNotFoundError:
            return None
        if len(raw) > limit:
            raise ValueError('Unexpected file size.')
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError('Expected an object.')
        return result

    def _load(self):
        counts = self._read(self.data, 40000) or {}
        if len(counts) > 256 or any(not re.fullmatch(r'[a-f0-9]{64}', key)
                                   or type(count) is not int or not 1 <= count <= 10 for key, count in counts.items()):
            raise ValueError('鼠标学习数据格式无效。')
        routes = self._read(self.routes, 150000) or {}
        for key, record in routes.items():
            if (len(routes) > 256 or not re.fullmatch(r'[a-f0-9]{64}', key)
                    or not isinstance(record, dict) or set(record) != {'app', 'zone', 'after'}
                    or not isinstance(record['app'], str) or not re.fullmatch('[a-f0-9]{0,16}', record['app'])
                    or type(record['zone']) is not int or not 0 <= record['zone'] <= 8
                    or not isinstance(record['after'], dict) or len(record['after']) > 4
                    or any(not re.fullmatch('[a-f0-9]{64}', prev) or type(num) is not int or not 1 <= num <= 99
                           for prev, num in record['after'].items())):
                raise ValueError('鼠标学习步骤格式无效。')
        self.details = {k: v for k, v in routes.items() if k in counts}
        self.counts = counts
        self.loaded = True

    def configure(self, enabled):
        with self.lock:
            _write(self.preference, {'enabled': enabled})
            self.enabled, self.message = enabled, ''
            if not enabled:
                self._stop_locked()
            return self.status()

    def status(self):
        with self.lock:
            if self.available:
                self._load_existing()
            return {'enabled': self.enabled, 'available': self.available, 'active': self.hook_id is not None and not self.stop.is_set(),
                    'targets': len(self.counts), 'apps': len({d['app'] for d in self.details.values() if d['app']}),
                    'routes': sum(len(r['after']) for r in self.details.values()), 'samples': sum(self.counts.values()), 'message': self.message}

    def records(self):
        with self.lock:
            self._load_existing()
            return [{'target': key[:8], 'count': count, 'app': self.details.get(key, {}).get('app', '')[:6],
                     'zone': self.details.get(key, {}).get('zone'),
                     'after': {k[:8]: n for k, n in self.details.get(key, {}).get('after', {}).items()}}
                    for key, count in reversed(self.counts.items())]

    def clear(self):
        with self.lock:
            self.configure(False)
            with self.training.locked(timeout=.25):
                for path in (self.routes, self.data):
                    if path.is_symlink():
                        raise ValueError('无法清除链接文件。')
                    path.unlink(missing_ok=True)
            self.counts, self.details, self.loaded, self.message = {}, {}, True, ''
            return self.status()

    def sync(self, native_ready):
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.hook and not self.hook.is_alive() and not self.worker.is_alive():
                self.hook = self.worker = self.source = None
            if not (native_ready and self.available and self.enabled):
                self._stop_locked()
            elif self.hook is None and not self.message:
                try:
                    self.source = self.source_factory()
                except (ImportError, OSError, AttributeError):
                    self.message = 'Windows 鼠标学习组件不可用。'
                    return
                self.stop = Event()
                events = Queue(maxsize=16)
                self.hook = Thread(target=self._watch, args=(events,), name='xiayuluo-mouse-observation', daemon=True)
                self.worker = Thread(target=self._consume, args=(events,), name='xiayuluo-mouse-learning', daemon=True)
                self.hook.start()
                self.worker.start()
        finally:
            self.lock.release()

    def _watch(self, events):
        try:
            self.source.watch(events, self.stop, self._ready)
        except Exception:
            with self.lock:
                self.message = 'Windows 鼠标观察未启动。'
        finally:
            self.stop.set()
            with self.lock:
                self.hook_id = None

    def _ready(self, thread_id):
        with self.lock:
            self.hook_id = thread_id

    def _consume(self, events):
        with self.lock:
            self._load_existing()
        while not self.stop.is_set():
            try:
                point, foreground = events.get(timeout=.2)
            except Empty:
                continue
            try:
                button = self.source.observe(point, foreground)
                if button is not None:
                    self.observe(button)
                else:
                    with self.lock:
                        self.last = None
            except (OSError, ValueError):
                with self.lock:
                    self.message = '鼠标示范暂未保存，原训练数据已保留。'

    def _load_existing(self):
        if not self.loaded and self.data.is_file():
            try:
                with self.training.locked(timeout=.25):
                    self._load()
            except (OSError, ValueError):
                self.message = '鼠标示范暂不可用，原训练数据已保留。'

    def observe(self, button):
        with self.lock:
            if (not self.enabled or self.stop.is_set() or PRIVATE.search(button.label)
                    or CONFIRM.search(button.label)):
                self.last = None
                return
            with self.training.locked(timeout=.25):
                self._load()
                count = self.counts.get(button.identity, 0)
                updated = dict(self.counts)
                updated.pop(button.identity, None)
                updated[button.identity] = min(10, count + 1)
                if len(updated) > 256:
                    updated.pop(next(iter(updated)))
                details = {k: v for k, v in self.details.items() if k in updated}
                after = dict(details.get(button.identity, {}).get('after', {}))
                now = time.monotonic()
                if self.last and now - self.last[1] < 15 and self.last[0] in updated and self.last[0] != button.identity:
                    prev = self.last[0]
                    after[prev] = min(99, after.get(prev, 0) + 1)
                    after = dict(sorted(after.items(), key=lambda pair: -pair[1])[:4])
                details[button.identity] = {'app': button.app, 'zone': button.zone, 'after': after}
                _write(self.routes, details)
                _write(self.data, updated)
                self.details, self.last = details, (button.identity, now)
                self.counts = updated
                self.message = ''

    def suggest(self, text, *, previous=None):
        label = requested_label(text)
        with self.lock:
            source = self.source
            if not (label and self.enabled and source and not self.stop.is_set()):
                return None
            self._load_existing()
            if not self.counts:
                return None
        try:
            if PRIVATE.search(label) or CONFIRM.search(label):
                return None
            if hasattr(source, 'candidates'):
                matches = source.candidates(label) or []
            else:
                button = source.find(label)
                matches = [button] if button else []
        except (OSError, ValueError):
            return None
        with self.lock:
            if not self.enabled or self.stop.is_set():
                return None
            trained = [b for b in matches if b.identity in self.counts]
            if len(matches) == 1:
                return trained[0] if trained else None
            # Only repeated, unambiguous sequences may resolve a duplicate label.
            predicted = [b for b in trained if (meta := self.details.get(b.identity))
                         and (meta['app'], meta['zone']) == (b.app, b.zone)
                         and meta['after'].get(previous, 0) >= 2]
            return predicted[0] if len(predicted) == 1 else None

    def _stop_locked(self):
        self.last = None
        self.stop.set()
        if self.hook_id is not None:
            self.source.quit(self.hook_id)

    def close(self):
        with self.lock:
            self._stop_locked()
            threads = self.hook, self.worker
        for thread in threads:
            if thread is not None:
                thread.join(3)
