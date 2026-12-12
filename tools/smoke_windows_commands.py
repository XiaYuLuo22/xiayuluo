"""Exercise the desktop command against a visible control on the Windows CI runner."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx
from fastapi.testclient import TestClient

from assistant.config import Settings
from assistant.mouse_learning import WindowsButtons
from assistant.server import create_app
from tools.smoke_windows_app import stop_child


def verify_button():
    import win32gui
    import win32process

    # The separate process supplies a real native push button in the foreground.
    fixture = subprocess.Popen([sys.executable, '-c',
                                'import ctypes; ctypes.windll.user32.MessageBoxW('
                                '0, "Mouse learning test", "Xiayuluo fixture", 0x50000)'])
    try:
        deadline = monotonic() + 8
        while monotonic() < deadline and fixture.poll() is None:
            window = win32gui.GetForegroundWindow()
            if window and win32process.GetWindowThreadProcessId(window)[1] == fixture.pid:
                handle = win32gui.GetDlgItem(window, 1)
                if handle:
                    left, top, right, bottom = win32gui.GetWindowRect(handle)
                    point = ((left + right) // 2, (top + bottom) // 2)
                    source = WindowsButtons()
                    button = source.observe(point, window)
                    assert button is not None and source.find(button.label) == button, button
                    assert source.observe(point, 0) is None
                    return True
            sleep(.05)
        raise RuntimeError('The separate Windows button fixture did not open in the foreground.')
    finally:
        stop_child(fixture)


def verify(directory):
    import tkinter as tk
    from win32com.client import Dispatch

    def forbid_network(*args):
        raise AssertionError('The command fixture attempted a model call.')

    def fixture(path):
        return create_app(Settings(data_dir=str(path), api_key='fixture-only', chat_provider='api',
                                   approval_mode='auto', desktop_enabled=True, voice_autostart=False),
                          transport=httpx.MockTransport(forbid_network))

    app = fixture(directory)
    ready, reason = app.state.desktop.available()
    if not ready:
        raise RuntimeError(reason)
    window = tk.Tk()
    window.title('Xiayuluo Windows command test')
    window.geometry('360x150+100+100')
    window.attributes('-topmost', True)
    target = tk.Canvas(window, width=318, height=92, bg='#245c85', highlightthickness=0)
    target.pack(expand=True)
    target.create_text(159, 46, text='显示桌面', fill='white', font=('Microsoft YaHei UI', 20))
    shell = Dispatch('Shell.Application')
    clicks, errors, plans = [], [], []

    def show_desktop(event):
        clicks.append((event.x_root, event.y_root))
        try:
            shell.ToggleDesktop()
        except Exception as error:
            errors.append(str(error))

    target.bind('<ButtonRelease-1>', show_desktop)
    window.update()
    window.focus_force()
    window.update()
    left, top = target.winfo_rootx(), target.winfo_rooty()
    x, y = left + target.winfo_width() // 2, top + target.winfo_height() // 2

    async def plan(message, snapshot, provider, transport=None):
        if message != '回到桌面' or snapshot['image'].convert('RGB').getpixel((left + 20, top + 20)) != (36, 92, 133):
            raise ValueError('The labeled Windows test control was not visible in the fresh screenshot.')
        plans.append((snapshot['width'], snapshot['height']))
        return {'action': 'click', 'x': x, 'y': y, 'scroll': 0, 'message': '已定位测试窗口中的显示桌面按钮。',
                'width': snapshot['width'], 'height': snapshot['height']}

    app.state.mouse_planner.plan = plan

    def exercise(test_app, native):
        with TestClient(test_app, base_url='http://127.0.0.1') as client:
            client.headers['X-Assistant-Token'] = client.get('/api/bootstrap').json()['token']
            session = client.post('/api/sessions').json()['id']
            body = {'session_id': session, 'message': '回到桌面'}
            blocked = client.post('/api/chat', json=body)
            assert blocked.status_code == 409
            assert client.post('/api/mouse-control', json={'enabled': True}).json()['enabled']
            def send():
                response = client.post('/api/chat', json={**body, 'mouse_control': True, 'mouse_only': True})
                response.raise_for_status()
                packets = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
                assert packets[-1]['type'] == 'done', packets
                return packets

            packets = send()
            if native:
                first = next(packet['task_result'] for packet in packets if 'task_result' in packet)
                assert first['state'] == 'verified', first
                repeated = next(packet['task_result'] for packet in send() if 'task_result' in packet)
                assert repeated == {'state': 'verified', 'message': 'Windows 桌面已在前台。'}, repeated
            return packets

    def run(pool, test_app, native=False):
        future = pool.submit(exercise, test_app, native)
        deadline = monotonic() + 20
        while not future.done() and monotonic() < deadline:
            window.update()
            sleep(.015)
        assert future.done(), 'The Windows command failed to finish in 20 seconds.'
        return future.result()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert not app.state.desktop.wait_for_windows_desktop(timeout=0), 'Expected the fixture to have focus.'
            native = fixture(directory / 'native')
            native.state.presentation, native.state.native_window_open = 'desktop', True
            native.state.mouse_learning.enabled = False
            native.state.mouse_planner.plan = forbid_network
            native_packets = run(pool, native, native=True)
            shell.ToggleDesktop()  # Restore the fixture before exercising the visual path.
            window.deiconify()
            window.lift()
            window.focus_force()
            window.update()
            assert not app.state.desktop.wait_for_windows_desktop(timeout=0), 'Expected the fixture to retake focus.'
            packets = run(pool, app)
        assert clicks == [(x, y)] and len(plans) == 1 and not errors, (clicks, plans, errors)
        result = next(packet['task_result'] for packet in packets if 'task_result' in packet)
        timing = next(packet['timing'] for packet in packets if packet.get('timing', {}).get('stage') == 'tool')
        assert timing['name'] == 'desktop_mouse' and timing['outcome'] == 'completed'
        native_result = next(packet['task_result'] for packet in native_packets if 'task_result' in packet)
        native_timing = next(packet['timing'] for packet in native_packets if packet.get('timing', {}).get('stage') == 'tool')
        assert native_result['state'] == 'verified', native_result
        assert native_timing['name'] == 'desktop_show' and native_timing['outcome'] == 'completed', native_timing
        return {'scope': 'real Windows screenshot and mouse click, controlled visual planner, labeled runner fixture',
                'blocked_with_mouse_off': True, 'fresh_plans': len(plans), 'delivered_clicks': len(clicks),
                'shell_action': 'Shell.Application.ToggleDesktop called by the fixture', 'tool': timing,
                'desktop_result': result, 'screen_size': plans[0], 'native_tool': native_timing,
                'native_shell_action': 'Shell.Application.ToggleDesktop', 'native_result': native_result,
                'already_on_desktop_verified': True}
    finally:
        window.destroy()


if __name__ == '__main__':
    if sys.platform != 'win32' or os.getenv('GITHUB_ACTIONS') != 'true':
        raise SystemExit('This test drives the pointer on an isolated Windows GitHub Actions runner.')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='xiayuluo-win-command-') as temporary:
        evidence = verify(Path(temporary))
        evidence['native_button_resolved'] = verify_button()
    result = json.dumps(evidence, ensure_ascii=False)
    args.output.write_text(result + '\n', encoding='utf-8')
    print(result)
