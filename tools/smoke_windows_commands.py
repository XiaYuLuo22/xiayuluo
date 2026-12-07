"""Exercise the desktop command against a visible control on the Windows CI runner."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx
from fastapi.testclient import TestClient

from assistant.config import Settings
from assistant.server import create_app


def verify(directory):
    import tkinter as tk
    from win32com.client import Dispatch

    def forbid_network(request):
        raise AssertionError(f'The command fixture attempted a network model call to {request.url.host}.')

    app = create_app(Settings(data_dir=str(directory), api_key='fixture-only', chat_provider='api',
                              approval_mode='auto', desktop_enabled=True, voice_autostart=False),
                     transport=httpx.MockTransport(forbid_network))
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

    def exercise():
        with TestClient(app, base_url='http://127.0.0.1') as client:
            client.headers['X-Assistant-Token'] = client.get('/api/bootstrap').json()['token']
            session = client.post('/api/sessions').json()['id']
            body = {'session_id': session, 'message': '回到桌面'}
            blocked = client.post('/api/chat', json=body)
            assert blocked.status_code == 409 and not plans and not clicks
            assert client.post('/api/mouse-control', json={'enabled': True}).json()['enabled']
            response = client.post('/api/chat', json={**body, 'mouse_control': True, 'mouse_only': True})
            response.raise_for_status()
            packets = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]
            assert packets[-1]['type'] == 'done', packets
            return packets

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(exercise)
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
        return {'scope': 'real Windows screenshot and mouse click, controlled visual planner, labeled runner fixture',
                'blocked_with_mouse_off': True, 'fresh_plans': len(plans), 'delivered_clicks': len(clicks),
                'shell_action': 'Shell.Application.ToggleDesktop called by the fixture', 'tool': timing,
                'desktop_result': result, 'screen_size': plans[0]}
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
    result = json.dumps(evidence, ensure_ascii=False)
    args.output.write_text(result + '\n', encoding='utf-8')
    print(result)
