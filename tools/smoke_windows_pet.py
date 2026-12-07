"""Verify the installed app can resize and pin its own Windows window."""
import argparse
import base64
import ctypes
from ctypes import wintypes
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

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
    face = (left + round(width * .29), top + round(height * .17),
            left + round(width * .71), top + round(height * .46))
    y = top + round(height * .34)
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


def verify_webview(debug_port, application_url, evidence):
    from PIL import Image, ImageChops
    from websockets.sync.client import connect

    deadline = time.monotonic() + 10
    page_socket = None
    with httpx.Client(trust_env=False, timeout=1) as client:
        while time.monotonic() < deadline and not page_socket:
            try:
                targets = client.get(f'http://127.0.0.1:{debug_port}/json/list').raise_for_status().json()
                page_socket = next((item['webSocketDebuggerUrl'] for item in targets
                                    if item.get('url', '').rstrip('/') == application_url), None)
            except (httpx.HTTPError, ValueError):
                pass
            if not page_socket:
                time.sleep(.15)
    if not page_socket:
        raise RuntimeError('The installed WebView2 did not expose the isolated loopback test page.')
    address = urlsplit(page_socket)
    if address.scheme != 'ws' or address.hostname != '127.0.0.1' or address.port != debug_port:
        raise RuntimeError('Unexpected address for the installed WebView2 test page.')

    with connect(page_socket, open_timeout=5, close_timeout=1, proxy=None, max_size=4 * 1024 * 1024) as socket:
        sequence = 0

        def call(method, **params):
            nonlocal sequence
            sequence += 1
            socket.send(json.dumps({'id': sequence, 'method': method, 'params': params}))
            deadline = time.monotonic() + 5
            while (remaining := deadline - time.monotonic()) > 0:
                packet = json.loads(socket.recv(timeout=remaining))
                if packet.get('id') == sequence:
                    if packet.get('error'):
                        raise RuntimeError(f'WebView2 test method failed: {method}.')
                    return packet['result']
            raise RuntimeError(f'WebView2 test timed out: {method}.')

        read_pose = '''(() => {
          const pet = document.querySelector('#pet-character');
          const canvas = pet?.querySelector('canvas');
          const box = canvas?.getBoundingClientRect();
          return {animated: pet?.dataset.animated, visible: !canvas?.hidden, width: canvas?.width, height: canvas?.height,
            compact: document.body.classList.contains('desktop-pet'), box: box?.toJSON(),
            model: pet?.querySelector('img')?.alt,
            cubism: window.Live2DCubismCore?.Version?.csmGetVersion(),
            hint: document.querySelector('#pet-hint')?.textContent};
        })()'''
        call('Emulation.setEmulatedMedia', features=[{'name': 'prefers-reduced-motion', 'value': 'no-preference'}])
        deadline = time.monotonic() + 10
        while True:
            pose = call('Runtime.evaluate', expression=read_pose, returnByValue=True)['result'].get('value', {})
            if pose.get('animated') == 'true' and pose.get('visible') and pose.get('compact'):
                break
            if time.monotonic() >= deadline or pose.get('animated') == 'false':
                raise RuntimeError(f'The installed WebView2 did not render the animated model: {pose}.')
            time.sleep(.15)
        box = pose['box']
        if pose.get('model') != 'Mao 桌宠' or pose.get('cubism') != 0x05000000:
            raise RuntimeError(f'The installed WebView2 did not use Mao and the pinned Cubism Core: {pose}.')
        if abs(pose['width'] / pose['height'] - .8) > .02:
            raise RuntimeError(f'The installed WebView2 did not frame Mao in a portrait canvas: {pose}.')
        clip = {key: box[key] for key in ('x', 'y', 'width', 'height')}
        y = box['top'] + box['height'] * .27
        frames = []
        for offset in (.24, .76):
            call('Input.dispatchMouseEvent', type='mouseMoved', x=box['left'] + box['width'] * offset, y=y)
            time.sleep(.3)
            frame = call('Page.captureScreenshot', format='png', clip={**clip, 'scale': 1})['data']
            frames.append(Image.open(BytesIO(base64.b64decode(frame))).convert('RGB'))
        if not ImageChops.difference(*frames).getbbox():
            raise RuntimeError('The installed WebView2 drew a static character after two pointer movements.')
        if evidence:
            frame = call('Page.captureScreenshot', format='png')['data']
            (evidence / 'windows-live2d.png').write_bytes(base64.b64decode(frame))
        return {'live2d_canvas': 'animated', 'capture': 'installed WebView2', 'canvas_size': [pose['width'], pose['height']],
                'model': 'Mao', 'cubism_core': '5.0.0'}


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
                try:
                    animation = verify_webview(debug_port, base, evidence)
                except Exception as webview_probe:
                    try:
                        animation = verify_animation(user32, compact['bounds'], evidence)
                    except Exception as error:
                        raise RuntimeError(f'WebView2 probe: {webview_probe}. Native capture: {error}') from error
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
