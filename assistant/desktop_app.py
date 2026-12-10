"""Native desktop window and an owned loopback service, in one process."""
import asyncio
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import replace
import logging
import json
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Lock, Thread, Timer
from tempfile import mkdtemp, mkstemp
from tempfile import gettempdir
import shutil
import time

import httpx
import uvicorn

from .config import Settings
from .companion import PET_SIZES
from .pet_region import apply_region, clear_region, validate_runs
from .server import create_app
from .single_instance import SingleInstance
from .speech import NativeSpeech
from .training_storage import assert_training_separate, paths_overlap, resolve_training_root
from . import __version__


def acknowledge_update_health():
    """One-shot, private helper acknowledgement after service + native window ready."""
    raw = os.environ.pop("XIAYULUO_UPDATE_HEALTH", None)
    if raw is None:
        return False
    try:
        if len(raw) > 8192:
            return False
        data = json.loads(raw)
        if (set(data) != {"nonce", "version", "acknowledgement"} or data["version"] != __version__
                or not isinstance(data["nonce"], str) or len(data["nonce"]) != 64
                or any(character not in "0123456789abcdef" for character in data["nonce"])):
            return False
        target = Path(data["acknowledgement"])
        temporary = Path(gettempdir()).resolve()
        if (not target.is_absolute() or target.name != "health-ready.json"
                or not target.parent.name.startswith("xiayuluo-update-")
                or not target.parent.resolve().is_relative_to(temporary) or not target.parent.is_dir()):
            return False
        for path in (target, *target.parents):
            if os.path.lexists(path):
                info = path.lstat()
                if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                    return False
        descriptor, temporary_name = mkstemp(prefix=".health-ready-", dir=target.parent)
        partial = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"nonce": data["nonce"], "version": __version__, "ready": True}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            # Publish the complete document at once; the helper must not race a
            # half-written JSON file and incorrectly roll back a healthy App.
            os.link(partial, target, follow_symlinks=False)
        finally:
            partial.unlink(missing_ok=True)
        return True
    except (ValueError, TypeError, KeyError, OSError):
        return False


def configuration_directory():
    if not getattr(sys, "frozen", False):
        return Path.cwd()
    if sys.platform == "win32":
        root = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        return Path(root) / "Xiayuluo"
    return Path.home() / ".local/share/xiayuluo"


def prepare_settings(directory):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    config_file = directory / ".env"
    if not config_file.exists():
        resource_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
        template = resource_root / ".env.example"
        content = template.read_text(encoding="utf-8") if template.is_file() else (
            "# XiaYuLuo local configuration; restart the app after editing.\n"
            "OPENAI_API_KEY=\nCODEX_WORKSPACE=\nDESKTOP_ENABLED=false\n")
        if sys.platform == "win32":
            content = content.replace("DESKTOP_ENABLED=false", "DESKTOP_ENABLED=true")
        # Exclusive creation preserves a config created concurrently by another instance.
        try:
            with config_file.open("x", encoding="utf-8") as stream:
                stream.write(content)
        except FileExistsError:
            pass
    settings = Settings.load(config_file)
    data_dir = Path(settings.data_dir)
    if not data_dir.is_absolute():
        data_dir = directory / data_dir
    workspace = Path(settings.codex_workspace) if settings.codex_workspace else None
    if workspace and not workspace.is_absolute():
        workspace = directory / workspace
    return replace(settings, data_dir=str(data_dir.resolve()),
                   codex_workspace=str(workspace.resolve()) if workspace else ""), config_file


class LocalService:
    """Reserve a private ephemeral port; never attach to or stop another server."""
    def __init__(self, settings, config_file=None, app_factory=create_app):
        self.voice_autostart = settings.voice_autostart
        self.app = app_factory(settings)
        self.app.state.presentation = "desktop"
        self.app.state.config_file = str(config_file) if config_file else ""
        self.speech_data_dir = settings.data_dir
        self.azure_speech = settings.azure_speech
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", settings.port if settings.mobile_enabled else 0))
        self.port = self.listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
            loop="asyncio", log_level="warning", log_config=None, access_log=False,
            timeout_graceful_shutdown=3))
        self.error = None
        self.thread = Thread(target=self._run, name="xiayuluo-local-service", daemon=True)
        self.stop_lock = Lock()
        self.stopped = False

    def _run(self):
        try:
            self.server.run(sockets=[self.listener])
        except BaseException as error:
            self.error = error

    def start(self, timeout=10):
        self.thread.start()
        deadline = time.monotonic() + timeout
        # The loopback readiness request must not be routed through a remote proxy.
        with httpx.Client(trust_env=False, timeout=.5) as client:
            while time.monotonic() < deadline:
                if not self.thread.is_alive():
                    self.stop()
                    raise RuntimeError("本地服务启动失败，请检查日志和配置。") from self.error
                if self.server.started:
                    try:
                        if client.get(self.url + "/").status_code == 200:
                            from .voice import DesktopVoice
                            # Owned loopback service only; never write its token to disk/logs.
                            bootstrap = client.get(self.url + "/api/bootstrap").json()
                            self.app.state.speech = NativeSpeech(self.speech_data_dir, azure=self.azure_speech)
                            self.app.state.voice = DesktopVoice(self.url, bootstrap["token"], autostart=self.voice_autostart,
                                                                speech=self.app.state.speech, data_dir=self.speech_data_dir)
                            return self
                    except httpx.HTTPError:
                        pass
                time.sleep(.02)
        self.stop()
        raise RuntimeError("本地服务未在 10 秒内就绪。")

    def on_window_shown(self):
        with self.stop_lock:
            if not self.stopped and not self.app.state.native_window_open:
                self.app.state.native_window_open = True
                acknowledge_update_health()
                self.app.state.native_startup_requested = True

    def stop(self):
        with self.stop_lock:
            if self.stopped:
                return
            self.app.state.native_window_open = False
            if self.app.state.voice:
                self.app.state.voice.stop()
            speech = getattr(self.app.state, 'speech', None)
            if speech is not None:
                speech.close()
            self.app.state.voice_consents.revoke_owner("desktop")
            self.server.should_exit = True
            if self.thread.is_alive():
                self.thread.join(timeout=12)
            if self.thread.is_alive():
                raise RuntimeError("本地服务仍在停止任务，请稍后退出。")
            self.listener.close()
            self.app.state.memory.close()
            self.stopped = True


def open_directory(directory):
    if sys.platform == "win32":
        os.startfile(str(directory))
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(directory)])


def update_location_safe(install_dir, config_file, settings):
    protected = [Path(settings.data_dir), Path(config_file)]
    if settings.codex_workspace:
        protected.append(Path(settings.codex_workspace))
    try:
        protected.append(resolve_training_root(settings.training_dir or None))
        assert_training_separate(install_dir, protected)
        return not any(paths_overlap(path, install_dir) for path in protected)
    except (OSError, ValueError):
        return False


def set_pet_backdrop(form, compact):
    import ctypes
    from ctypes import wintypes

    dwm = ctypes.WinDLL('dwmapi')
    handle = form.Handle.ToInt64()
    dwm.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, ctypes.c_void_p]
    dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    if compact:
        # Transparent WebView2 pixels are composed over the extended DWM frame.
        # The corner, border and backdrop attributes are available on Windows 11.
        attributes = ((33, 1), (34, 0xFFFFFFFE), (38, 1))
    else:
        form.update_title_bar_theme()
        attributes = ((33, 0), (34, 0xFFFFFFFF))
    for attribute, value in attributes:
        setting = wintypes.DWORD(value)
        dwm.DwmSetWindowAttribute(handle, attribute, ctypes.byref(setting), ctypes.sizeof(setting))
    inset = -1 if compact else 0
    margins = (ctypes.c_int * 4)(inset, inset, inset, inset)
    if dwm.DwmExtendFrameIntoClientArea(handle, ctypes.byref(margins)) < 0:
        raise OSError('Windows could not update the desktop pet backdrop.')


def desktop_pet_controller(window, initial_size='medium'):
    room_placement = None
    pet_location = None
    watching_theme = False
    pet_size = initial_size
    shape_generation = 0

    def queue_gui(callback):
        from System import Action

        result = Future()

        def run():
            if result.set_running_or_notify_cancel():
                try:
                    result.set_result(callback(window.native))
                except Exception as error:
                    result.set_exception(error)

        window.native.BeginInvoke(Action(run))
        return result

    def clip_window(width, height, runs):
        validate_runs(width, height, runs)
        generation = shape_generation

        def apply(form):
            return (room_placement is not None and generation == shape_generation
                    and apply_region(form, width, height, runs))

        result = queue_gui(apply)
        try:
            return result.result(timeout=1)
        except TimeoutError:
            result.cancel()
            return False

    window.expose(clip_window)

    def fit_pet(form, screen, position=None):
        from System.Drawing import Point

        area = screen.WorkingArea
        width, height = PET_SIZES[pet_size]
        dpi_scale = max(1, form.DeviceDpi) / 96
        fit = min(1, area.Width / (width * dpi_scale), area.Height / (height * dpi_scale))
        window.resize(round(width * fit), round(height * fit))
        x = position.X if position is not None else area.Right - form.Width - 16
        y = position.Y if position is not None else area.Top + 16
        form.Location = Point(max(area.Left, min(x, area.Right - form.Width)),
                              max(area.Top, min(y, area.Bottom - form.Height)))

    async def resize(size):
        from System.Windows.Forms import Screen

        def apply(form):
            nonlocal pet_size, shape_generation
            old = pet_size
            pet_size = size
            try:
                if room_placement is not None:
                    position = form.Location
                    shape_generation += 1
                    fit_pet(form, Screen.FromPoint(position), position)
            except Exception:
                pet_size = old
                raise

        await asyncio.wait_for(asyncio.wrap_future(queue_gui(apply)), timeout=3)

    async def set_mode(enabled):
        from System import Action
        from Microsoft.Win32 import SystemEvents
        from System.Drawing import Color, Size
        from System.Windows.Forms import FormBorderStyle, FormWindowState, MenuStrip, Screen

        form = window.native
        result = Future()

        def theme_changed(*_):
            def refresh_backdrop():
                if room_placement is not None:
                    try:
                        set_pet_backdrop(form, True)
                    except OSError:
                        logging.getLogger(__name__).warning('Could not refresh the desktop pet backdrop', exc_info=True)

            if room_placement is not None:
                with suppress(Exception):
                    form.BeginInvoke(Action(refresh_backdrop))

        def stop_watching_theme(*_):
            SystemEvents.UserPreferenceChanged -= theme_changed

        def restore(placement, compact=False):
            bounds, state, maximize_box, on_top, style, background, web_background, menus, min_size = placement
            form.WindowState = FormWindowState.Normal
            form.MinimumSize = min_size
            form.FormBorderStyle = style
            form.BackColor = background
            form.webview.DefaultBackgroundColor = web_background
            for menu, visible in menus:
                menu.Visible = visible
            form.MaximizeBox = maximize_box
            form.Bounds = bounds
            form.WindowState = state
            window.on_top = on_top
            set_pet_backdrop(form, compact)
            form.Invalidate(True)

        def apply():
            nonlocal room_placement, pet_location, watching_theme, shape_generation
            if not result.set_running_or_notify_cancel():
                return
            before = None
            try:
                state = form.WindowState
                bounds = form.Bounds if state == FormWindowState.Normal else form.RestoreBounds
                menus = [(control, control.Visible) for control in form.Controls if isinstance(control, MenuStrip)]
                before = (bounds, state, form.MaximizeBox, window.on_top, form.FormBorderStyle, form.BackColor,
                          form.webview.DefaultBackgroundColor, menus, form.MinimumSize)
                shape_generation += 1
                if enabled:
                    screen = Screen.FromPoint(pet_location) if pet_location is not None else Screen.FromControl(form)
                    form.WindowState = FormWindowState.Normal
                    form.MaximizeBox = False
                    form.FormBorderStyle = getattr(FormBorderStyle, 'None')
                    for menu, _ in menus:
                        menu.Visible = False
                    form.BackColor = Color.Black
                    form.webview.DefaultBackgroundColor = Color.FromArgb(0, 0, 0, 0)
                    form.MinimumSize = Size(0, 0)
                    fit_pet(form, screen, pet_location)
                    window.on_top = True
                    set_pet_backdrop(form, True)
                    if not watching_theme:
                        # pywebview reapplies its Mica backdrop after a Windows theme change.
                        form.FormClosed += stop_watching_theme
                        SystemEvents.UserPreferenceChanged += theme_changed
                        watching_theme = True
                    form.Invalidate(True)
                    room_placement = before
                else:
                    location = form.Location
                    clear_region(form)
                    restore(room_placement)
                    room_placement = None
                    pet_location = location
                result.set_result(None)
            except Exception as error:
                if before is not None:
                    with suppress(Exception):
                        restore(before, compact=not enabled)
                logging.getLogger(__name__).warning('Could not switch the desktop pet window', exc_info=True)
                result.set_exception(error)

        # A close handler can be waiting for the local service on the GUI thread.
        # Queue the change and bound the wait instead of blocking that thread.
        form.BeginInvoke(Action(apply))
        await asyncio.wait_for(asyncio.wrap_future(result), timeout=3)

    return set_mode, resize


def run_window(settings, config_file, *, webview_module=None, debug=False, instance=None):
    if webview_module is None:
        try:
            import webview as webview_module
        except ImportError as error:
            raise RuntimeError('缺少桌面依赖，请安装 pip install -e ".[app,desktop]"。') from error
    if sys.stderr is None:
        logging.getLogger("pywebview").handlers.clear()
        logging.getLogger("pywebview").propagate = True
    from webview.menu import Menu, MenuAction

    service = LocalService(settings, config_file)
    window = None
    try:
        service.start()
        webview_module.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        webview_module.settings["ALLOW_FILE_URLS"] = False
        webview_module.settings["ALLOW_DOWNLOADS"] = True
        webview_module.settings["IGNORE_SSL_ERRORS"] = False
        window = webview_module.create_window("夏鱼洛", service.url, width=1440, height=960,
            min_size=(360, 400), background_color="#fcfaf8", text_select=True,
            confirm_close=True, transparent=sys.platform == "win32")
        if window is None:
            raise RuntimeError("无法创建桌面窗口。")
        if sys.platform == "win32":
            service.app.state.set_desktop_pet, service.app.state.resize_desktop_pet = desktop_pet_controller(
                window, service.app.state.pet_preferences.size)
            service.app.state.desktop_pet_start_pending = True
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            install_dir = Path(sys.executable).resolve().parent
            # Never swap an installation containing configured memory/config data.
            if update_location_safe(install_dir, config_file, settings):
                protected_paths = [str(service.app.state.training_storage.root), str(Path(settings.data_dir).absolute()),
                                   str(Path(config_file).absolute())]
                if settings.codex_workspace:
                    protected_paths.append(str(Path(settings.codex_workspace).absolute()))
                def restart_with_stage(stage):
                    # The old binary directory must be unlockable: run the helper outside it.
                    helper_dir = Path(mkdtemp(prefix="xiayuluo-update-"))
                    try:
                        helper = helper_dir / "XiayuluoUpdater.exe"
                        # The new signed bundle's helper understands the new
                        # App's acknowledgement protocol; do not reuse stale code.
                        shutil.copyfile(stage / "XiayuluoUpdater.exe", helper)
                        job = helper_dir / "job.json"
                        job.write_text(json.dumps({"pid": os.getpid(), "install": str(install_dir),
                                                   "stage": str(stage), "protected_paths": protected_paths,
                                                   "version": json.loads((stage / "build-info.json").read_text(encoding="utf-8"))["version"]}), encoding="utf-8")
                        subprocess.Popen([str(helper), str(job)], cwd=helper_dir,
                                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
                    except Exception:
                        shutil.rmtree(helper_dir)
                        shutil.rmtree(stage)
                        raise
                    def restart():
                        window.confirm_close = False  # Already explicitly confirmed by the update dialog.
                        window.destroy()
                    Timer(.5, restart).start()

                def install_update(updater):
                    restart_with_stage(updater.prepare(install_dir))

                def import_update(updater):
                    selected = window.create_file_dialog(webview_module.FileDialog.OPEN, allow_multiple=False,
                        file_types=("夏鱼洛签名更新包 (*.xyupdate)",))
                    if not selected:
                        return False
                    restart_with_stage(updater.prepare_local(selected[0], install_dir))
                    return True
                service.app.state.install_update = install_update
                service.app.state.install_local_update = import_update
        # Closing the native window cancels active streams and owned Codex subprocesses.
        window.events.closing += service.stop
        window.events.shown += service.on_window_shown
        if instance is not None:
            window.events.shown += lambda: instance.set_window(window)
        menu = [Menu("夏鱼洛", [
            MenuAction("打开配置目录", lambda: open_directory(Path(config_file).parent)),
            MenuAction("打开日志目录", lambda: open_directory(Path(settings.data_dir))),
            MenuAction("重新加载界面", lambda: window.load_url(service.url)),
            MenuAction("退出", window.destroy),
        ])]
        if sys.platform == "win32":
            # Initialize WebView2 with an alpha surface so a later frameless resize can use it.
            os.environ["WEBVIEW2_DEFAULT_BACKGROUND_COLOR"] = "00000000"
        webview_module.start(gui="edgechromium" if sys.platform == "win32" else None,
            debug=debug, private_mode=True, http_server=False, menu=menu,
            localization={"global.quitConfirmation": "退出夏鱼洛并停止正在执行的任务？",
                          "global.ok": "确定", "global.cancel": "取消"})
    finally:
        service.stop()


def show_error(message):
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "夏鱼洛 · 启动失败", 0x10)
    elif sys.stderr is not None:
        print(message, file=sys.stderr)


def main(debug=False):
    directory = configuration_directory()
    instance = None
    try:
        instance = SingleInstance()
        if not instance.acquire():
            return 0  # Existing session owner has been asked to show its window.
        settings, config_file = prepare_settings(directory)
        Path(settings.data_dir).mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(Path(settings.data_dir) / "desktop.log",
            maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root = logging.getLogger()
        root.addHandler(handler)
        root.setLevel(logging.WARNING)
        try:
            # A frozen --windowed app has no stdout/stderr; avoid console handlers.
            if sys.stderr is None:
                logging.getLogger("pywebview").handlers.clear()
                logging.getLogger("pywebview").propagate = True
            run_window(settings, config_file, debug=debug, instance=instance)
        finally:
            root.removeHandler(handler)
            handler.close()
        return 0
    except Exception:
        message = ("夏鱼洛未能启动。请确认 .env 配置有效、app 依赖已安装，Windows 10/11 上的 Microsoft Edge WebView2 Runtime 可用。\n"
                   f"配置目录：{directory}\n如没有图形桌面，可使用 python -m assistant --serve 进行后端开发。")
        show_error(message)
        return 1
    finally:
        if instance is not None:
            instance.close()
