"""Verify the installed app can animate and move its own transparent Windows window."""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import httpx

from tools.smoke_windows_app import isolated_environment, reserve_port, stop_child


FIRST_LINE = '我想折一条蓝色纸船。'
FOLLOW_UP = '纸船做好后可以放在窗边。'


def configure_companion_fixture(directory):
    # Exercise the same CLI path as an npm installation without a network account.
    launcher = directory / 'codex.cmd'
    launcher.write_text('@exit /b 1\n', encoding='ascii')
    entry = directory / 'node_modules/@openai/codex/bin/codex.js'
    entry.parent.mkdir(parents=True)
    lines = json.dumps([FIRST_LINE, FOLLOW_UP, '纸船'])
    entry.write_text(f"""
const fs = require('node:fs');
if (process.argv[2] === 'login') {{
  console.log('Logged in using ChatGPT');
}} else {{
  const [first, followUp, topic] = {lines};
  const input = JSON.parse(fs.readFileSync(0, 'utf8'));
  const resumed = input.possible_next_topic === topic && input.recent_utterances.includes(first);
  const text = JSON.stringify({{message: resumed ? followUp : first, next_topic: topic, motion: 'still'}});
  console.log(JSON.stringify({{type: 'item.completed', item: {{type: 'agent_message', text}}}}));
}}
""", encoding='utf-8')
    data_dir = directory / 'memory'
    data_dir.mkdir()
    (data_dir / 'speech.json').write_text('{"schema":1,"enabled":true,"voice_id":""}', encoding='ascii')
    node = shutil.which('node')
    if node is None:
        raise RuntimeError('The native companion test requires the Node.js launcher.')
    subprocess.run([node, str(entry), 'login', 'status'], check=True, timeout=20, capture_output=True)
    return launcher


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
            'topmost': bool(user32.GetWindowLongW(handle, -20) & 0x0008),  # GWL_EXSTYLE, WS_EX_TOPMOST
            'caption': (user32.GetWindowLongW(handle, -16) & 0x00C00000) == 0x00C00000}


def count_pixels(image, color):
    return next((count for count, rgb in image.getcolors(image.width * image.height) if rgb == color), 0)


def verify_transparency(user32, bounds, evidence):
    from PIL import ImageGrab
    from tkinter import Tk

    left, top, right, bottom = bounds
    backdrop = Tk()
    try:
        backdrop.overrideredirect(True)
        backdrop.geometry(f'{right - left + 24}x{bottom - top + 24}{left - 12:+}{top - 12:+}')
        user32.SetCursorPos(left + (right - left) // 2, top + (bottom - top) // 2)
        for color in ('#b1c4d6', '#d4c4dc'):
            backdrop.configure(background=color)
            backdrop.update()
            expected = tuple(bytes.fromhex(color[1:]))
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                frame = ImageGrab.grab(bbox=tuple(bounds), all_screens=True, include_layered_windows=True).convert('RGB')
                corners = [(8, 8), (frame.width - 9, 8),
                           (8, frame.height - 9), (frame.width - 9, frame.height - 9)]
                if all(frame.getpixel(point) == expected for point in corners):
                    break
                backdrop.update()
                time.sleep(.1)
            else:
                actual = [frame.getpixel(point) for point in corners]
                raise RuntimeError(f'The desktop pet did not show the backdrop through all four corners ({expected=}, {actual=}).')
            center = frame.crop((frame.width // 3, frame.height // 4, frame.width * 2 // 3, frame.height * 3 // 4))
            if center.width * center.height - count_pixels(center, expected) < 400:
                raise RuntimeError('The desktop pet was transparent but the model was missing from the native capture.')
        bubbles = ((.17, .31), (.12, .50), (.19, .71), (.82, .71), (.88, .50), (.83, .28))
        for index, (x, y) in enumerate(bubbles):
            x, y = round(frame.width * x), round(frame.height * y)
            sample = frame.crop((x - 10, y - 10, x + 10, y + 10))
            fill = (37, 38, 49) if index == 0 else (255, 255, 255)
            if count_pixels(sample, fill) < 100:
                raise RuntimeError(f'The native window did not draw bubble {index + 1} beside Mao.')
        if evidence:
            frame.save(evidence / 'windows-pet-transparency.png')
        clicks = []
        backdrop.bind('<Button-1>', lambda event: clicks.append((event.x_root, event.y_root)))
        for point in ((left + 8, top + 8), (right - 9, bottom - 9)):
            user32.SetCursorPos(*point)
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            user32.mouse_event(0x0004, 0, 0, 0, 0)
            deadline = time.monotonic() + 2
            while point not in clicks and time.monotonic() < deadline:
                backdrop.update()
                time.sleep(.05)
            if point not in clicks:
                raise RuntimeError('The installed pet intercepted a click in its transparent area.')
        return len(bubbles)
    finally:
        backdrop.destroy()


def verify_drag(user32, handle, bounds):
    left, top, right, bottom = bounds
    x = left + round((right - left) * .55)
    y = top + round((bottom - top) * .42)
    user32.SetCursorPos(x, y)
    time.sleep(.2)
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    if user32.GetAncestor(user32.WindowFromPoint(wintypes.POINT(x, y)), 2) != handle:  # GA_ROOT
        raise RuntimeError('The owned pet window was not at the starting point of the drag.')
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
    try:
        for step in range(1, 7):
            user32.SetCursorPos(x - step * 8, y + step * 4)
            time.sleep(.07)
    finally:
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
    moved = window_status(user32, handle)
    if abs(moved['bounds'][0] - left) < 20 or not moved['topmost'] or moved['caption']:
        raise RuntimeError(f'Dragging the installed desktop pet did not move its own window: {bounds} -> {moved}.')
    return moved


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
        user32.SetCursorPos(left + round(width * .52), y)
        time.sleep(.29)
        before = ImageGrab.grab(bbox=face, all_screens=True).convert('RGB')
        user32.SetCursorPos(left + round(width * .62), y)
        time.sleep(.29)
        after = ImageGrab.grab(bbox=face, all_screens=True).convert('RGB')
        different = ImageChops.difference(before, after).convert('L').point(threshold).histogram()[255]
        if different >= 100:
            if evidence:
                ImageGrab.grab(bbox=tuple(bounds), all_screens=True).save(evidence / 'windows-live2d.png')
            return {'live2d_canvas': 'animated', 'capture': 'native Windows window', 'changed_pixels': different}
    raise RuntimeError(f'The installed character did not move in native capture ({different} changed pixels).')


def change_mode(client, user32, handle, enabled):
    deadline = time.monotonic() + 12
    next_key = 0
    key = 0x77 if enabled else 0x1B  # F8 / Esc
    while time.monotonic() < deadline:
        status = client.get('/api/status').raise_for_status().json()['runtime']['desktop_pet']
        if status['enabled'] is enabled:
            return
        if time.monotonic() >= next_key:
            user32.SetForegroundWindow(handle)
            if user32.GetForegroundWindow() != handle:
                raise RuntimeError('The owned desktop window could not be focused for the mode shortcut.')
            user32.keybd_event(key, 0, 0, 0)
            user32.keybd_event(key, 0, 0x0002, 0)
            next_key = time.monotonic() + 3
        time.sleep(.15)
    raise RuntimeError(f'The installed app did not switch desktop pet mode with the window shortcut ({enabled=}).')


def wait_for_desktop(client, user32, process, version):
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
                if runtime['desktop_pet']['available'] and runtime['desktop_pet']['enabled']:
                    client.headers['X-Assistant-Token'] = bootstrap['token']
                    return handle
            except httpx.HTTPError:
                pass
        time.sleep(.15)
    raise RuntimeError('The installed app did not show its Windows desktop window.')


def wait_for_companion(client, expected):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        status = client.get('/api/window/companion').raise_for_status().json()
        if status['failure']:
            raise RuntimeError(f'The installed companion reported an error: {status["failure"]}')
        if status['last']:
            if status['last']['message'] != expected:
                raise RuntimeError(f'The installed companion did not produce the expected line: {status["last"]}')
            return
        time.sleep(.2)
    raise RuntimeError('The installed companion did not publish its expected line.')


def unavailable_output(issue):
    return issue.startswith(('Windows 没有可用的默认音频输出', '无法打开 Windows 音频输出', '无法读取 Windows 音频输出设备'))


def verify_startup_greeting(client):
    deadline = time.monotonic() + 22
    while time.monotonic() < deadline:
        greeting = client.get('/api/greeting').raise_for_status().json()
        if greeting['phase'] == 'played':
            status = client.get('/api/speech').raise_for_status().json()
            if status['output'].get('frames', 0) > 0:
                return {'phase': 'played_to_windows_output', 'output': status['output']}
            raise RuntimeError('The installed startup greeting did not report non-silent output.')
        if greeting['phase'] == 'error' and unavailable_output(greeting['message']):
            return {'phase': 'windows_output_unavailable', 'reason': greeting['message']}
        if greeting['phase'] not in ('waiting', 'queued'):
            raise RuntimeError(f'The startup greeting did not try to play: {greeting}.')
        time.sleep(.15)
    raise RuntimeError('The installed app never attempted its automatic startup greeting.')


def verify_playback(client, route, expected):
    stopped = client.post('/api/speech/stop').raise_for_status().json()
    client.post(route, json={'generation': stopped['generation']}).raise_for_status()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = client.get('/api/speech').raise_for_status().json()
        if status['phase'] == 'idle' and not status['speaking']:
            output = status['output']
            if output.get('frames', 0) > 0:
                if any(output.get(key) != value for key, value in expected.items()):
                    raise RuntimeError(f'Unexpected playback source for {route}: {output}')
                return {'phase': 'played_to_windows_output', 'output': output}
            issue = status['output_error']
            if unavailable_output(issue):
                return {'phase': 'windows_output_unavailable', 'reason': issue}
            raise RuntimeError(f'{route} did not produce audio: {issue or status["message"]}')
        time.sleep(.15)
    raise RuntimeError(f'{route} never completed.')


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
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetForegroundWindow.restype = wintypes.HWND

    with TemporaryDirectory(prefix='xiayuluo-native-smoke-') as temporary:
        directory = Path(temporary)
        port = reserve_port()
        env = isolated_environment(directory, port)
        # The existing mobile setting only selects a known port on the owned loopback listener.
        env.update(MOBILE_ENABLED='true', LOCALAPPDATA=str(directory / 'local'),
                   CODEX_EXECUTABLE=str(configure_companion_fixture(directory)))
        env['WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'] = '--enable-unsafe-swiftshader --use-angle=swiftshader'
        command = [str(executable.resolve())]
        options = dict(cwd=directory, env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        client_animations = wintypes.BOOL()
        change_motion = (os.environ.get('GITHUB_ACTIONS') == 'true'
                         and user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(client_animations), 0)
                         and not client_animations.value)
        process = None
        try:
            if change_motion:
                # Restore the disposable runner's original motion setting after the check.
                change_motion = bool(user32.SystemParametersInfoW(0x1043, 0, ctypes.c_void_p(1), 2))
            process = subprocess.Popen(command, **options)
            base = f'http://127.0.0.1:{port}'
            with httpx.Client(base_url=base, trust_env=False, timeout=5) as client:
                handle = wait_for_desktop(client, user32, process, version)
                automatic = window_status(user32, handle)
                if automatic['caption'] or not automatic['topmost']:
                    raise RuntimeError('Windows launch did not enter the native desktop pet.')
                startup_greeting = verify_startup_greeting(client)
                wait_for_companion(client, FIRST_LINE)
                speech = client.get('/api/speech').raise_for_status().json()
                if not speech['available'] or speech['engine'] != 'character':
                    raise RuntimeError(f'The installed app did not select the bundled character voice: {speech["message"]}')
                azure_speech = speech.get('azure_speech', {})
                if azure_speech.get('voice_id') != 'azure-speech-xiaoyi' or azure_speech.get('ready') is not False:
                    raise RuntimeError('The installed app did not show unconfigured Azure Speech settings.')
                change_mode(client, user32, handle, enabled=False)
                original = window_status(user32, handle)
                change_mode(client, user32, handle, enabled=True)
                compact = window_status(user32, handle)
                width, height = compact['logical_size']
                if not compact['topmost'] or compact['caption'] or abs(width - 380) > 6 or abs(height - 480) > 6:
                    raise RuntimeError(f'The owned window did not become a frameless compact topmost window: {compact}.')
                animation = verify_animation(user32, compact['bounds'], evidence)
                moved = verify_drag(user32, handle, compact['bounds'])
                bubbles = verify_transparency(user32, moved['bounds'], evidence)
                path = '/api/window/desktop-pet'
                client.post(path, json={'enabled': True, 'size': 'small'}).raise_for_status()
                small = window_status(user32, handle)['logical_size']
                client.post(path, json={'enabled': True, 'size': 'large'}).raise_for_status()
                large = window_status(user32, handle)['logical_size']
                if not small[0] < width < large[0] or not small[1] < height < large[1]:
                    raise RuntimeError(f'The pet did not resize at the two presets: {small}, {large}')
                change_mode(client, user32, handle, enabled=False)
                restored = window_status(user32, handle)
                if restored != original or owned_window(user32, process.pid) != handle:
                    raise RuntimeError(f'The original window placement was not restored: {original} -> {restored}.')
                report = {'normal_size': original['logical_size'], 'pet_size': compact['logical_size'],
                          'pet_topmost': True, 'frameless': True, 'dragged': True, 'transparent_corners': True,
                          'floating_controls': bubbles, 'same_window_restored': True, 'started_in_pet': True,
                          'click_through': True, 'size_presets': [small, compact['logical_size'], large], **animation}
                report['startup_greeting'] = startup_greeting
                input_status = client.get('/api/voice').raise_for_status().json()
                if input_status['endpoint_ms'] != 1800 or input_status['running']:
                    raise RuntimeError('The installed voice service did not report the default with the microphone off.')
                saved_voice = next((voice for voice in speech['voices'] if 'Zira' in voice['name']), None)
                if saved_voice is None:
                    saved_voice = next((voice for voice in speech['voices'] if voice['source'] == 'installed-system'
                                        and not voice['chinese']), None)
                if saved_voice:
                    profile = client.post('/api/speech', json={'enabled': True, 'voice_id': saved_voice['id']}).raise_for_status().json()
                    if profile.get('chinese_fallback') != speech['voice_name']:
                        raise RuntimeError('The installed App did not select its bundled Chinese voice for Chinese text.')
                    report['saved_system_voice'] = saved_voice['name']
                report['voice_preview'] = {**verify_playback(client, '/api/speech/preview', {'voice_name': speech['voice_name']}),
                                           'endpoint_ms': input_status['endpoint_ms']}
                report['output_test'] = verify_playback(client, '/api/speech/output-test', {'kind': 'tone'})
                devices = client.get('/api/speech/outputs').raise_for_status().json()
                report['windows_playback_endpoints'] = len(devices['items'])

            stop_child(process)
            port = reserve_port()
            env['ASSISTANT_PORT'] = str(port)
            process = subprocess.Popen(command, **options)
            with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=5) as client:
                wait_for_desktop(client, user32, process, version)
                if saved_voice:
                    profile = client.get('/api/speech').raise_for_status().json()
                    if profile['voice_id'] != saved_voice['id']:
                        raise RuntimeError('The Windows voice preference did not survive restarting the installed App.')
                    report['startup_with_saved_system_voice'] = verify_startup_greeting(client)
                wait_for_companion(client, FOLLOW_UP)
            report['companion_memory_after_restart'] = 'passed'
            report['bundled_character_voice'] = 'ready'
            report['azure_speech'] = 'available to configure; local voice selected'
            return report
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
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    report = json.dumps(verify(args.executable, args.version, args.evidence))
    if args.report:
        args.report.write_text(report, encoding='utf-8')
    print(report)
