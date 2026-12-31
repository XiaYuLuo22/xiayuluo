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
from tools.windows_task_trials import trials


def fixture(path):
    def forbid_network(request):
        raise AssertionError(f'The command fixture attempted a model call to {request.url.host}.')

    return create_app(Settings(data_dir=str(path), api_key='fixture-only', chat_provider='api',
                               approval_mode='auto', desktop_enabled=True, voice_autostart=False),
                      transport=httpx.MockTransport(forbid_network))


def exercise(app, *, native=False):
    with TestClient(app, base_url='http://127.0.0.1') as client:
        client.headers['X-Assistant-Token'] = client.get('/api/bootstrap').json()['token']
        session = client.post('/api/sessions').json()['id']
        body = {'session_id': session, 'message': '回到桌面'}
        assert client.post('/api/chat', json=body).status_code == 409
        control = client.post('/api/mouse-control', json={'enabled': True}).json()
        assert control['enabled']
        body['mouse_generation'] = control['generation']

        def send():
            response = client.post('/api/chat', json={**body, 'mouse_control': True, 'mouse_only': True})
            response.raise_for_status()
            packets = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
            assert packets[-1]['type'] == 'done', packets
            return packets

        packets = send()
        if native:
            result = next(packet['task_result'] for packet in packets if 'task_result' in packet)
            assert result['state'] == 'verified', result
            again = send()
            repeated = next(packet['task_result'] for packet in again if 'task_result' in packet)
            checks = [{'grant': True, 'tool': next(r['timing'] for r in stream if r.get('timing', {}).get('stage') == 'tool'),
                       'result': next(r['task_result'] for r in stream if 'task_result' in r), 'steps': steps}
                      for stream, steps in ((packets, 1), (again, 0))]
            print('::notice title=Desktop twice::' + json.dumps(checks, ensure_ascii=False), flush=True)
            assert repeated == {'state': 'verified', 'message': 'Windows 桌面已在前台。'}, repeated
        return packets


def verify_native(directory):
    import win32gui
    import win32process

    # The separate process supplies a real native push button in the foreground.
    dialog = subprocess.Popen([sys.executable, '-c',
                               'import ctypes; ctypes.windll.user32.MessageBoxW('
                               '0, "Mouse learning test", "Xiayuluo fixture", 0x50000)'])
    try:
        deadline = monotonic() + 8
        while monotonic() < deadline and dialog.poll() is None:
            window = win32gui.GetForegroundWindow()
            if (window and win32process.GetWindowThreadProcessId(window)[1] == dialog.pid
                    and win32gui.GetClassName(window) == '#32770'
                    and win32gui.GetWindowText(window) == 'Xiayuluo fixture'):
                children = []
                win32gui.EnumChildWindows(window, lambda handle, _: children.append(handle) or True, None)
                handle = next((child for child in children if win32gui.IsWindowVisible(child)
                               and win32gui.GetClassName(child) == 'Button'), None)
                if handle is not None:
                    left, top, right, bottom = win32gui.GetWindowRect(handle)
                    point = ((left + right) // 2, (top + bottom) // 2)
                    source = WindowsButtons()
                    button = source.observe(point, window)
                    assert button is not None and source.find(button.label) == button, button
                    assert source.observe(point, 0) is None
                    app = fixture(directory)
                    try:
                        app.state.presentation, app.state.native_window_open = 'desktop', True
                        app.state.mouse_learning.enabled = False
                        packets = exercise(app, native=True)
                    finally:
                        app.state.memory.close()
                    evidence = next(packet['task_result'] for packet in packets if 'task_result' in packet)
                    timing = next(packet['timing'] for packet in packets if packet.get('timing', {}).get('stage') == 'tool')
                    assert timing['name'] == 'desktop_show' and timing['outcome'] == 'completed', timing
                    return {'native_button_resolved': True, 'native_tool': timing, 'native_result': evidence,
                            'native_shell_action': 'Shell.Application.MinimizeAll with guarded modal fallback', 'already_on_desktop_verified': True}
            sleep(.05)
        raise RuntimeError('The separate Windows button fixture did not open in the foreground.')
    finally:
        stop_child(dialog)


def verify_visual(directory):
    import tkinter as tk
    from win32com.client import Dispatch

    shell = Dispatch('Shell.Application')
    app = fixture(directory)
    ready, reason = app.state.desktop.available()
    if not ready:
        app.state.memory.close()
        raise RuntimeError(reason)
    window = tk.Tk()
    window.title('Xiayuluo Windows command test')
    window.geometry('360x150+100+100')
    window.attributes('-topmost', True)
    target = tk.Canvas(window, width=318, height=92, bg='#245c85', highlightthickness=0)
    target.pack(expand=True)
    target.create_text(159, 46, text='显示桌面', fill='white', font=('Microsoft YaHei UI', 20))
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

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(exercise, app)
            deadline = monotonic() + 20
            while not future.done() and monotonic() < deadline:
                window.update()
                sleep(.015)
            assert future.done(), 'The Windows command failed to finish in 20 seconds.'
            packets = future.result()
        assert clicks == [(x, y)] and len(plans) == 1 and not errors, (clicks, plans, errors)
        result = next(packet['task_result'] for packet in packets if 'task_result' in packet)
        timing = next(packet['timing'] for packet in packets if packet.get('timing', {}).get('stage') == 'tool')
        assert timing['name'] == 'desktop_mouse' and timing['outcome'] == 'completed'
        if result['state'] == 'verified':
            # Leave Show Desktop before opening a fresh native-command fixture.
            shell.ToggleDesktop()
        return {'scope': 'real Windows screenshot and mouse click, controlled visual planner, labeled runner fixture',
                'blocked_with_mouse_off': True, 'fresh_plans': len(plans), 'delivered_clicks': len(clicks),
                'shell_action': 'Shell.Application.ToggleDesktop called by the fixture', 'tool': timing,
                'desktop_result': result, 'screen_size': plans[0]}
    finally:
        window.destroy()
        app.state.memory.close()


if __name__ == '__main__':
    if sys.platform != 'win32' or os.getenv('GITHUB_ACTIONS') != 'true':
        raise SystemExit('This test drives the pointer on an isolated Windows GitHub Actions runner.')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='xiayuluo-win-command-') as temporary:
        directory = Path(temporary)
        evidence = verify_native(directory / 'native')
        # desktop_show may have first imported pythoncom on its worker thread.
        # The Tk fixture separately uses Shell.Application on the main thread.
        import pythoncom
        pythoncom.CoInitialize()
        try:
            evidence.update(verify_visual(directory / 'visual'))
        finally:
            pythoncom.CoUninitialize()
        app = fixture(directory / 'tasks')
        try:
            evidence['tasks'] = trials(app)
        finally:
            app.state.memory.close()
        print('::notice title=Windows command evidence::' + json.dumps(evidence, ensure_ascii=False), flush=True)
        required = {'打开文件资源管理器', '打开设置并找到显示选项', '打开记事本并输入“夏鱼洛 046”', '切换到文件资源管理器',
                    '打开资源管理器，然后打开记事本，再切换到文件资源管理器', '按下 Alt+Tab',
                    '点击不存在的测试入口046，然后点击不存在的测试按钮046', 'Esc'}
        passed = {row['goal'] for row in evidence['tasks'] if row.get('passed')}
        if required - passed:
            raise RuntimeError(f'Unverified Windows tasks: {required - passed}')
    result = json.dumps(evidence, ensure_ascii=False)
    args.output.write_text(result + '\n', encoding='utf-8')
    print(result)
