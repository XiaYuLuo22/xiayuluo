"""Exercise real Windows shell/UIA and input through the local chat API in Actions."""
import ctypes
import json
import os
from time import monotonic

from fastapi.testclient import TestClient

from assistant.windows_input import Takeover


def trials(app):
    import win32api
    import win32gui
    if os.getenv('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('Requires an isolated Windows runner.')
    app.state.presentation, app.state.native_window_open = 'desktop', True
    results = []
    with TestClient(app, base_url='http://127.0.0.1') as client:
        client.headers['X-Assistant-Token'] = client.get('/api/bootstrap').json()['token']
        session = client.post('/api/sessions').raise_for_status().json()['id']
        grant = client.post('/api/mouse-control', json={'enabled': True}).raise_for_status().json()
        assert grant['enabled']

        def task(text, expected='verified'):
            start = monotonic()
            body = {'session_id': session, 'message': text, 'mouse_control': True,
                    'mouse_only': True, 'mouse_generation': grant['generation']}

            def packets(response):
                response.raise_for_status()
                return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: ')]

            stream = packets(client.post('/api/chat', json=body))
            pending = next((r['action'] for r in stream if 'action' in r), None)
            if pending:
                assert pending['tool'] == 'desktop_task' and pending['arguments']['goal'] == text
                stream = packets(client.post('/api/actions/' + pending['id'] + '/approve'))
            report = next((r['task_result'] for r in stream if 'task_result' in r), None)
            if not report:
                raise AssertionError(stream)
            hwnd = win32gui.GetForegroundWindow()
            row = {'goal': text, 'approved': bool(pending), 'state': report['state'], 'steps': report['steps'],
                   'elapsed_ms': round(1000*(monotonic()-start)), 'passed': report['state'] == expected,
                   'foreground': win32gui.GetClassName(hwnd) if hwnd else None, 'message': report['message']}
            if expected == 'failed':
                row['passed'] = row['passed'] and '未找到唯一可见目标' in report['message'] and report['steps'] == 0
            results.append(row)
            print('::notice title=Windows task::' + json.dumps(row, ensure_ascii=False), flush=True)
            return row

        task('打开文件资源管理器')
        if ctypes.windll.kernel32.GetDriveTypeW('E:\\') in (2, 3, 6) and os.path.isdir('E:\\'):
            task('打开 E 盘')
        else:
            results.append({'goal': '打开 E 盘', 'state': 'skipped', 'reason': 'E: is not an available local volume'})
        task('打开记事本并输入“夏鱼洛 046”')
        task('切换到文件资源管理器')
        task('打开资源管理器，然后打开记事本，再切换到文件资源管理器')
        task('按下 Alt+Tab')
        task('打开设置并找到显示选项')
        task('点击不存在的测试入口046，然后点击不存在的测试按钮046', 'failed')
        # Injecting Esc on the isolated runner tests the actual stop path. Injected
        # pointer moves must not be reported as a human taking over the device.
        from assistant.computer import Paused
        with Takeover(lambda: None) as watch:
            start = monotonic()
            win32api.keybd_event(0x1B, 0, 0, 0)
            try:
                try:
                    watch.wait(.4)
                except Paused:
                    results.append({'goal': 'Esc', 'state': 'paused', 'passed': True, 'steps': 0,
                                    'elapsed_ms': round(1000*(monotonic()-start))})
                else:
                    raise AssertionError('Esc did not interrupt control')
            finally:
                win32api.keybd_event(0x1B, 0, 2, 0)
        client.post('/api/mouse-control', json={'enabled': False}).raise_for_status()
        assert not app.state.desktop.snapshots
    return results
