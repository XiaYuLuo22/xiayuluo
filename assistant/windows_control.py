"""Windows-only operations. Inputs are fixed intents, never executable paths or scripts."""
import contextlib
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import subprocess
from time import monotonic
from urllib.parse import unquote, urlparse

from .computer import CONFIRM, PRIVATE, Paused, SHORTCUTS
from .mouse_learning import WindowsButtons
from .windows_input import Takeover


PAGE_NAMES = {'display': ('显示', 'Display'), 'sound': ('声音', 'Sound'),
              'bluetooth': ('蓝牙', 'Bluetooth', 'Bluetooth & devices', '蓝牙和其他设备'),
              'about': ('关于', 'About'), 'appsfeatures': ('应用和功能', 'Apps & features', 'Installed apps', '安装的应用')}


def automation():
    """Use the .NET Framework UI Automation assemblies via the packaged pythonnet."""
    import clr
    root = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework64/v4.0.30319/WPF'
    for library in ('WindowsBase', 'UIAutomationTypes', 'UIAutomationClient'):
        dll = root / (library + '.dll')
        clr.AddReference(str(dll) if dll.is_file() else library)
    from System import IntPtr
    from System.Windows import Automation
    return Automation, IntPtr


def visible_controls(hwnd, names):
    api, ptr = automation()
    root = api.AutomationElement.FromHandle(ptr(hwnd))
    for name in names:
        query = api.PropertyCondition(api.AutomationElement.NameProperty, name)
        for element in root.FindAll(api.TreeScope.Descendants, query):
            item = element.Current
            if not item.IsOffscreen and item.IsEnabled and not item.IsPassword:
                yield item


def target_at(point):
    api, _ = automation()
    from System.Windows import Point
    element = api.AutomationElement.FromPoint(Point(*point))
    if element is None:
        raise ValueError('无法核实鼠标目标。')
    info = element.Current
    if info.IsPassword or info.IsOffscreen or not info.IsEnabled or PRIVATE.search(info.Name or ''):
        raise ValueError('目标不可用或涉及隐私。')
    return info.Name or '', info.ControlType.ProgrammaticName


def safe_window(gui, hwnd):
    if not hwnd or PRIVATE.search(gui.GetWindowText(hwnd)):
        raise ValueError('无法确认安全的目标窗口。')


class WindowsSession:
    def __init__(self, mouse, guard):
        self.mouse, self.driver = mouse, mouse.desktop.driver
        self.watch = Takeover(guard)
        self.previous = None
        self.editor = None
        self.stack = contextlib.ExitStack()

    def __enter__(self):
        import pythoncom
        import win32gui
        import win32process
        self.gui, self.process = win32gui, win32process
        self.buttons = WindowsButtons()
        self.deadline = monotonic() + 120
        self.stack.enter_context(self.watch)
        try:
            pythoncom.CoInitialize()
            self.stack.callback(pythoncom.CoUninitialize)
            self.check()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args):
        self.stack.close()

    def check(self):
        self.watch.check()
        if monotonic() > self.deadline:
            raise Paused('本轮已到两分钟上限。')

    def wait_for(self, observe, timeout=5):
        deadline = monotonic() + timeout
        while True:
            self.check()
            value = observe()
            if value or monotonic() >= deadline:
                return value
            self.watch.wait(.075)

    def windows(self, kind):
        import win32api
        candidates = []

        def collect(hwnd, _):
            try:
                cls = self.gui.GetClassName(hwnd)
                if not self.gui.IsWindowVisible(hwnd) or self.gui.GetWindowLong(hwnd, -20) & 0x08000080:
                    return True
                if cls in ('WorkerW', 'Progman', 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd'):
                    return True
                pid = self.process.GetWindowThreadProcessId(hwnd)[1]
                title = self.gui.GetWindowText(hwnd)
                if pid == os.getpid() or not title or PRIVATE.search(title):
                    return True
                if kind == 'switch':
                    if hwnd != self.gui.GetForegroundWindow():
                        candidates.append(hwnd)
                    return True
                handle = win32api.OpenProcess(0x1010, False, pid)
                try:
                    exe = Path(self.process.GetModuleFileNameEx(handle, 0)).name.lower()
                finally:
                    handle.Close()
                if ((kind == 'explorer' and cls in ('CabinetWClass', 'ExploreWClass') and exe == 'explorer.exe')
                        or (kind == 'notepad' and cls == 'Notepad' and exe == 'notepad.exe')
                        or (kind == 'settings' and exe in ('systemsettings.exe', 'applicationframehost.exe')
                            and (exe == 'systemsettings.exe' or title.lower() in ('settings', '设置')))):
                    candidates.append(hwnd)
            except self.buttons.errors:
                pass
            return True

        self.gui.EnumWindows(collect, None)
        return candidates

    @property
    def foreground(self):
        return self.gui.GetForegroundWindow()

    def focus(self, hwnd):
        safe_window(self.gui, hwnd)
        self.check()
        if self.gui.IsIconic(hwnd):
            self.gui.ShowWindow(hwnd, 9)
        if hwnd != self.foreground:
            with contextlib.suppress(*self.buttons.errors):
                self.gui.SetForegroundWindow(hwnd)
        if not self.wait_for(lambda: hwnd == self.foreground and not self.gui.IsIconic(hwnd), 1.2):
            raise ValueError('目标未进入前台，已停止。')

    def drive_window(self, drive):
        from win32com.client import Dispatch
        for window in Dispatch('Shell.Application').Windows():
            try:
                url = urlparse(str(window.LocationURL))
                if url.scheme == 'file' and not url.netloc and unquote(url.path).upper().rstrip('/') == f'/{drive}:':
                    hwnd = int(window.HWND)
                    if hwnd in self.windows('explorer'):
                        return hwnd
            except Exception:
                continue
        return None

    def open_app(self, kind, value):
        from win32com.client import Dispatch
        previous = self.windows(kind)
        front = self.foreground
        self.check()
        if kind == 'drive':
            path = value + ':\\'
            if c.windll.kernel32.GetDriveTypeW(path) not in (2, 3, 6) or not os.path.isdir(path):
                raise ValueError(f'{value} 盘不存在或不是可用本地磁盘。')
            handle = self.drive_window(value)
            if not handle:
                self.check()
                Dispatch('Shell.Application').Open(path)
                handle = self.wait_for(lambda: self.drive_window(value))
            if not handle:
                raise ValueError('未确认资源管理器打开了指定盘符。')
            self.focus(handle)
            if self.drive_window(value) != handle:
                raise ValueError('磁盘窗口已经改变。')
            return
        if kind == 'explorer':
            try:
                Dispatch('Shell.Application').Open(17)  # ssfDRIVES (This PC)
            except Exception:
                self.check()
                os.startfile('shell:MyComputerFolder')
        elif kind == 'notepad':
            subprocess.Popen([str(Path(os.environ['SystemRoot']) / 'System32/notepad.exe')])
        elif kind in ('settings', 'page'):
            os.startfile('ms-settings:' + value)
            kind = 'settings'
        else:
            raise ValueError('不支持该应用。')

        def opened():
            windows = self.windows(kind)
            new = next((h for h in windows if h not in previous), None)
            if kind == 'notepad':
                return new or (self.foreground if self.foreground in windows and self.foreground != front else None)
            return new or (windows[0] if windows else None)

        handle = self.wait_for(opened, 6)
        if not handle and kind == 'explorer':
            self.check()
            os.startfile('shell:MyComputerFolder')
            handle = self.wait_for(opened, 3)
        if not handle:
            raise ValueError('等待目标窗口超时。')
        self.focus(handle)
        if kind == 'notepad':
            self.editor = handle
        if kind == 'settings' and value:
            if not self.wait_for(lambda: self.foreground == handle and any(
                    item.ControlType.ProgrammaticName in ('ControlType.Text', 'ControlType.Header', 'ControlType.Pane')
                    for item in visible_controls(handle, PAGE_NAMES[value]))):
                raise ValueError('无法通过 UI 自动化确认指定设置页。')

    def edit_handle(self):
        if not self.editor or self.editor != self.foreground:
            return None
        import win32gui
        class GuiInfo(c.Structure):
            _fields_ = [('size', w.DWORD), ('flags', w.DWORD), ('active', w.HWND), ('focus', w.HWND),
                        ('other', w.HWND * 4), ('rect', w.RECT)]
        info = GuiInfo()
        info.size = c.sizeof(info)
        if not c.windll.user32.GetGUIThreadInfo(0, c.byref(info)) or not info.focus:
            return None
        if (win32gui.GetAncestor(info.focus, 2) == self.editor
                and win32gui.GetClassName(info.focus).lower() in ('edit', 'richeditd2dpt', 'richedit50w')
                and not win32gui.GetWindowLong(info.focus, -16) & (0x20 | 0x800)):
            return info.focus

    def read_editor(self, handle):
        """A timed-out read is unknown, never equivalent to an empty document."""
        buffer = c.create_unicode_buffer(520)
        result = c.c_size_t()
        if self.buttons.send(handle, 0x000D, len(buffer), c.addressof(buffer), 3, 450, c.byref(result)):
            return buffer.value.rstrip('\r\n')
        try:
            api, ptr = automation()
            field = api.AutomationElement.FromHandle(ptr(handle))
            if field.Current.IsPassword or not field.Current.HasKeyboardFocus:
                return None
            if field.GetCurrentPropertyValue(api.AutomationElement.IsTextPatternAvailableProperty):
                pattern = field.GetCurrentPattern(api.TextPattern.Pattern)
                return pattern.DocumentRange.GetText(520).rstrip('\r\n')
            pattern = field.GetCurrentPattern(api.ValuePattern.Pattern)
            return pattern.Current.Value.rstrip('\r\n')
        except Exception:
            return None  # A freshly launched editor may still be initializing.

    def editor_matches(self, handle, expected):
        if self.edit_handle() != handle:
            raise Paused('记事本焦点已改变。')
        text = self.read_editor(handle)
        if text is None:
            return False
        if not expected and text:
            raise ValueError('记事本不是空白文档，未输入。')
        return text == expected and self.edit_handle() == handle

    def perform(self, step):
        kind, value = step.kind, step.value
        if kind == 'desktop':
            result = self.mouse.desktop.show_windows_desktop(check=self.check)
            return None if result['state'] == 'verified' else result['message']
        if kind in ('drive', 'notepad', 'explorer', 'settings', 'page'):
            return self.open_app(kind, value)
        if kind in ('focus', 'switch'):
            target = value or 'switch'
            windows = self.windows(target)
            if not windows:
                raise ValueError('没有找到可切换的目标窗口。')
            self.focus(windows[0])
            return None
        if kind == 'type':
            handle = self.wait_for(self.edit_handle, 2)
            if not handle or self.editor not in self.windows('notepad'):
                raise ValueError('未找到新建的空白记事本，未输入。')
            if not self.wait_for(lambda: self.editor_matches(handle, ''), 4):
                raise ValueError('未能确认记事本为空，未输入。')
            self.watch.unicode(value, lambda: self.edit_handle() == handle)
            if not self.wait_for(lambda: self.editor_matches(handle, value), 4):
                return '已尝试输入，无法核实完整文字。'
            return None
        if kind == 'shortcut':
            before = self.foreground
            self.watch.wait(.35)
            if not before or self.foreground != before:
                raise Paused('前台窗口未稳定，未发出快捷键。')
            kind = SHORTCUTS[value]
            candidates = set(self.windows('switch')) if kind == 'switch' else None
            if candidates is not None and not candidates:
                raise ValueError('没有其他可核实的窗口。')
            self.watch.chord(*{'win+e': (0x5B, 0x45), 'win+i': (0x5B, 0x49), 'alt+tab': (0x12, 9)}[value])

            def switched():
                hwnd = self.foreground
                if hwnd not in (candidates if candidates is not None else self.windows(kind)):
                    return False
                self.watch.wait(.2)
                return self.foreground == hwnd and self.gui.IsWindowVisible(hwnd) and not self.gui.IsIconic(hwnd)

            if not self.wait_for(switched):
                return '未核实快捷键切换结果。'
            return None
        if kind in ('button', 'drag'):
            return self.named_action(step)
        raise ValueError('未识别本轮步骤。')

    def resolve(self, name, root):
        button = self.mouse.learning.suggest('点击' + name, previous=self.previous)
        if button is None:
            button = self.buttons.find(name)
        if button:
            return (button.x, button.y), button.identity
        matches = []
        for item in visible_controls(root, [name]):
            if item.ControlType.ProgrammaticName not in ('ControlType.Button', 'ControlType.MenuItem',
                    'ControlType.TabItem', 'ControlType.ListItem', 'ControlType.TreeItem', 'ControlType.Hyperlink'):
                continue
            box = item.BoundingRectangle
            point = int(box.X + box.Width / 2), int(box.Y + box.Height / 2)
            if (self.gui.GetAncestor(self.gui.WindowFromPoint(point), 2) == root
                    and target_at(point)[0] == name):
                matches.append(point)
        if len(matches) == 1:
            return matches[0], None
        return None

    def named_action(self, step):
        names = step.value.split('\n')
        for _ in range(2):
            self.check()
            root = self.buttons._target_window()
            safe_window(self.gui, root)
            targets = [self.resolve(name, root) for name in names]
            if all(targets) and root == self.buttons._target_window():
                break
            self.watch.wait(.25)
        else:
            raise ValueError('未找到唯一可见目标，未点击。')
        point, identity = targets[0]
        destination = targets[1][0] if len(targets) > 1 else None

        def recheck():
            if (root != self.buttons._target_window()
                    or [self.resolve(name, root) for name in names] != targets):
                raise Paused('按钮或窗口已变化。')

        before = self.driver.screenshot()
        self.watch.pointer('drag' if destination else 'click', point, self.driver, recheck, destination=destination)
        self.previous = identity
        self.watch.wait(.3)
        after = self.driver.screenshot()
        if destination:
            return '拖放已发送，请核对放置结果。'
        if before.tobytes() == after.tobytes():
            return '点击后没有观察到变化，已停止。'
        if self.gui.IsWindow(root) and self.buttons._target_window() == root and self.resolve(names[0], root) == targets[0]:
            return '点击后目标仍在原处，无法确认效果。'
        return None

    def visual_loop(self, goal, locate, trace):
        """Permit navigation only. A model's terminal response cannot verify completion."""
        seen = set()
        last = ''
        for _ in range(6):
            self.check()
            hwnd = self.buttons._target_window()
            safe_window(self.gui, hwnd)
            snap = self.mouse.capture()
            start = monotonic()
            try:
                snap['navigation'] = True
                plan = locate(f'{goal}\n上次观察：{last or "开始"}', snap)
                self.check()
                if plan['action'] == 'noop':
                    return '规划已停止，请核对目标界面。'
                args = self.mouse.proposal(plan, snap)
                point = args['x'], args['y']
                op = args['action']
                key = hwnd, op, point[0] // 24, point[1] // 24
                if op not in ('click', 'move', 'scroll') or key in seen:
                    return '遇到重复或超出导航范围的动作，已停止。'
                seen.add(key)
                if hwnd != self.buttons._target_window():
                    last = '窗口已变化，重新定位'
                    continue
                from .mouse import MouseArguments
                try:
                    self.mouse.desktop.validate_target(MouseArguments(**args))
                except ValueError:
                    last = '目标已变化，重新定位'
                    continue
                automation()
                label, role = target_at(point)
                if op == 'click' and (not label or CONFIRM.search(label) or
                        (role not in ('ControlType.TabItem', 'ControlType.TreeItem', 'ControlType.MenuItem')
                         and label not in goal)):
                    return '无法核实为安全的导航入口，请直接指定目标。'

                def recheck():
                    if (self.gui.GetAncestor(self.gui.WindowFromPoint(point), 2) != hwnd
                            or target_at(point) != (label, role)):
                        raise Paused('鼠标下的目标已经变化。')

                self.watch.pointer(op, point, self.driver, recheck, args['scroll'])
                self.watch.wait(.35)
                changed = self.driver.screenshot().tobytes() != snap['image'].tobytes()
                trace.append({'action': op, 'verified': False, 'changed': changed,
                              'elapsed_ms': round((monotonic() - start) * 1000)})
                last = f'{op} {point} 后' + ('画面变化' if changed else '画面未变化，尝试其他路径')
            finally:
                self.mouse.desktop.snapshots.pop(snap['id'], None)
        return '达到六次导航观察上限，已停止。'
