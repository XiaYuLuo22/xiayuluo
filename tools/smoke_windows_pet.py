"""Verify the installed app can resize and pin its own Windows window."""
import argparse
import ctypes
from ctypes import wintypes
import json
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


def verify_animation(debug_port, application_url, evidence):
    from playwright.sync_api import expect, sync_playwright

    endpoint = f'http://127.0.0.1:{debug_port}'
    with httpx.Client(trust_env=False, timeout=1) as client:
        deadline = time.monotonic() + 10
        while True:
            try:
                targets = client.get(f'{endpoint}/json/list').raise_for_status().json()
                if any(target.get('url', '').rstrip('/') == application_url for target in targets):
                    break
            except (httpx.HTTPError, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError('The installed WebView2 did not expose its local test page.')
            time.sleep(.1)
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
        page = next(page for context in browser.contexts for page in context.pages
                    if page.url.rstrip('/') == application_url)
        pet = page.locator('#pet-character')
        expect(pet).to_have_attribute('data-animated', 'true', timeout=12000)
        canvas = pet.locator('canvas')
        expect(canvas).to_be_visible()
        box = canvas.bounding_box()
        page.mouse.move(box['x'] + box['width'] * .24, box['y'] + box['height'] * .42)
        page.wait_for_timeout(260)
        before = canvas.screenshot()
        page.mouse.move(box['x'] + box['width'] * .76, box['y'] + box['height'] * .42)
        page.wait_for_timeout(260)
        if before == canvas.screenshot():
            raise RuntimeError('The installed Live2D canvas did not change after pointer movement.')
        pet.press('Enter')
        expect(page.locator('#pet-reaction')).to_have_text('嗨。')
        if evidence:
            page.screenshot(path=evidence / 'windows-live2d.png')
        return {'live2d_canvas': 'animated', 'keyboard_reaction': True}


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
        debug_port = reserve_port()
        while debug_port == port:
            debug_port = reserve_port()
        env = isolated_environment(directory, port)
        # The existing mobile setting only selects a known port on the owned loopback listener.
        env.update(MOBILE_ENABLED='true', LOCALAPPDATA=str(directory / 'local'))
        env['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = (
            f'--remote-debugging-port={debug_port} --remote-debugging-address=127.0.0.1 '
            '--enable-unsafe-swiftshader --use-angle=swiftshader')
        process = subprocess.Popen([str(executable.resolve())], cwd=directory, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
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
                animation = verify_animation(debug_port, base, evidence)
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
            stop_child(process)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('version')
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.executable, args.version, args.evidence)))
