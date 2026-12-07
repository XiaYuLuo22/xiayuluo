"""Verify the installed app can resize and pin its own Windows window."""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import httpx

from tools.smoke_windows_app import isolated_environment, reserve_port, stop_child


def owned_window(user32, pid):
    handles = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(handle, parameter):
        window_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(handle, ctypes.byref(window_pid))
        if window_pid.value == pid and user32.IsWindowVisible(handle):
            title = ctypes.create_unicode_buffer(64)
            user32.GetWindowTextW(handle, title, len(title))
            if title.value == '夏鱼洛':
                handles.append(handle)
                return False
        return True

    user32.EnumWindows(visit, 0)
    return next(iter(handles), None)


def window_status(user32, handle):
    bounds = wintypes.RECT()
    if not user32.GetWindowRect(handle, ctypes.byref(bounds)):
        raise OSError('Could not inspect the owned Windows window.')
    dpi = user32.GetDpiForWindow(handle) or 96
    return {'bounds': [bounds.left, bounds.top, bounds.right, bounds.bottom],
            'logical_size': [round((bounds.right - bounds.left) * 96 / dpi),
                             round((bounds.bottom - bounds.top) * 96 / dpi)],
            'topmost': bool(user32.GetWindowLongW(handle, -20) & 0x0008)}  # GWL_EXSTYLE, WS_EX_TOPMOST


def verify_animation(user32, bounds, evidence):
    from PIL import ImageChops, ImageGrab

    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    # Use the center of the owned window, away from the controls and mouse cursor.
    face = (left + round(width * .29), top + round(height * .25),
            left + round(width * .71), top + round(height * .54))
    y = top + round(height * .44)
    threshold = [0] * 24 + [255] * 232
    for _ in range(8):
        user32.SetCursorPos(left + round(width * .27), y)
        time.sleep(.29)
        before = ImageGrab.grab(bbox=face, all_screens=True).convert('RGB')
        user32.SetCursorPos(left + round(width * .73), y)
        time.sleep(.29)
        after = ImageGrab.grab(bbox=face, all_screens=True).convert('RGB')
        different = ImageChops.difference(before, after).convert('L').point(threshold).histogram()[255]
        if different >= 100:
            if evidence:
                ImageGrab.grab(bbox=tuple(bounds), all_screens=True).save(evidence / 'windows-live2d.png')
            return {'live2d_canvas': 'animated', 'capture': 'native Windows window', 'changed_pixels': different}
    raise RuntimeError(f'The installed character did not move in native capture ({different} changed pixels).')


def verify(executable, version, evidence=None):
    if sys.platform != 'win32':
        raise RuntimeError('Native desktop pet verification requires Windows.')
    user32 = ctypes.windll.user32
    user32.SetProcessDPIAware()
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]

    with TemporaryDirectory(prefix='xiayuluo-native-smoke-') as temporary:
        directory = Path(temporary)
        port = reserve_port()
        env = isolated_environment(directory, port)
        # The existing mobile setting only selects a known port on the owned loopback listener.
        env.update(MOBILE_ENABLED='true', LOCALAPPDATA=str(directory / 'local'))
        client_animations = wintypes.BOOL()
        change_motion = (os.environ.get('GITHUB_ACTIONS') == 'true'
                         and user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(client_animations), 0)
                         and not client_animations.value)
        process = None
        try:
            if change_motion:
                # Restore the disposable runner's original motion setting after the check.
                change_motion = bool(user32.SystemParametersInfoW(0x1043, 0, ctypes.c_void_p(1), 2))
            process = subprocess.Popen([str(executable.resolve())], cwd=directory, env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            base = f'http://127.0.0.1:{port}'
            with httpx.Client(base_url=base, trust_env=False, timeout=5) as client:
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError(f'Native app exited before readiness (code {process.returncode}).')
                    handle = owned_window(user32, process.pid)
                    if handle:
                        try:
                            bootstrap = client.get('/api/bootstrap', timeout=1).raise_for_status().json()
                            runtime = bootstrap['status']['runtime']
                            if runtime['version'] != version or runtime['presentation'] != 'desktop':
                                raise RuntimeError('Unexpected native app version or presentation.')
                            if runtime['desktop_pet']['available']:
                                break
                        except httpx.HTTPError:
                            pass
                    time.sleep(.15)
                else:
                    raise RuntimeError('The installed app did not show its Windows desktop window.')

                client.headers['X-Assistant-Token'] = bootstrap['token']
                original = window_status(user32, handle)
                path = '/api/window/desktop-pet'
                response = client.post(path, json={'enabled': True})
                if not response.is_success or not response.json().get('enabled'):
                    raise RuntimeError(f'The installed app could not enter desktop pet mode ({response.status_code}).')
                compact = window_status(user32, handle)
                width, height = compact['logical_size']
                if not compact['topmost'] or abs(width - 380) > 6 or abs(height - 480) > 6:
                    raise RuntimeError(f'The owned window did not become a compact topmost window: {compact}.')
                animation = verify_animation(user32, compact['bounds'], evidence)
                response = client.post(path, json={'enabled': False})
                if not response.is_success or response.json().get('enabled') is not False:
                    raise RuntimeError(f'The installed app could not return to the room ({response.status_code}).')
                restored = window_status(user32, handle)
                if restored != original or owned_window(user32, process.pid) != handle:
                    raise RuntimeError(f'The original window placement was not restored: {original} -> {restored}.')
                return {'normal_size': original['logical_size'], 'pet_size': compact['logical_size'],
                        'pet_topmost': True, 'same_window_restored': True, **animation}
        except Exception as error:
            log = directory / 'memory/desktop.log'
            if log.is_file():
                with log.open('rb') as stream:
                    stream.seek(max(0, log.stat().st_size - 1400))
                    tail = ' '.join(stream.read(1400).decode('utf-8', errors='replace').split())
                raise RuntimeError(f'{error} Desktop log: {tail}') from error
            raise
        finally:
            if process:
                stop_child(process)
            if change_motion:
                user32.SystemParametersInfoW(0x1043, 0, None, 2)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('version')
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.executable, args.version, args.evidence)))
