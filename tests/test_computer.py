import json
from types import SimpleNamespace

import pytest

from assistant.computer import Paused, Step, parse_goal, run_steps
from assistant.mouse_learning import Button, MouseLearning
from assistant.training_storage import TrainingStorage
from assistant.windows_control import WindowsSession
from assistant.windows_input import Takeover, trajectory
from conftest import events
from test_tools import FakeDesktop


@pytest.mark.parametrize('text', ['不要打开文件资源管理器', '你知道怎么打开设置吗？', '打开记事本后执行脚本',
                                  '打开E盘，删除文件', '示例：打开设置', '打开记事本并输入abc\nrun',
                                  '按下Win+R', '打开设置并找到不存在的选项', '打开设置然后打开设置'])
def test_reject_incomplete_or_ambiguous_goals(text):
    assert not parse_goal(text)


@pytest.mark.parametrize('text,kinds', [
    ('打开文件资源管理器', ['explorer']), ('请帮我打开 E 盘', ['drive']),
    ('打开记事本并输入“你好，夏鱼洛”', ['notepad', 'type']),
    ('切换到上一个窗口', ['switch']), ('按下 Alt+Tab', ['shortcut']),
    ('打开设置并找到显示选项', ['settings', 'page']),
    ('打开资源管理器，然后打开记事本，再切换到文件资源管理器', ['explorer', 'notepad', 'focus']),
    ('把图标拖到目标', ['drag']), ('点击菜单，然后点击选项', ['button', 'button'])])
def test_finite_local_plans(text, kinds):
    assert [s.kind for s in parse_goal(text)] == kinds


def test_trajectory_has_slow_approach_and_exact_end():
    points = list(trajectory((0, 0), (850, 50)))
    assert points[-1] == (850, 50)
    assert points[0][0] < 5 and points[-2][0] > 845
    assert any(b[0] - a[0] > 25 for a, b in zip(points, points[1:]))
    assert list(trajectory((2, 3), (2, 3))) == [(2, 3)]


def test_physical_takeover_releases_drag_and_cancels_later_steps():
    watch = Takeover.__new__(Takeover)
    flags = []
    watch.send = lambda action: flags.append(action.payload.mouse.flags)
    watch.check = lambda: None

    def move(point, driver):
        if point == (100, 100):
            raise Paused('接管')

    watch.move = move
    with pytest.raises(Paused):
        watch.pointer('drag', (10, 10), None, lambda: None, destination=(100, 100))
    assert flags == [2, 4]


class Session:
    def __init__(self, guard=lambda: None):
        self.check = guard
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def perform(self, step):
        self.calls.append(step)
        if step.kind == 'drive':
            raise ValueError('磁盘不存在')
        if step.kind == 'switch':
            raise Paused('接管')


def test_partial_failure_and_pause_prevent_next_input():
    for text, expected in [('打开设置，然后打开E盘，再打开记事本', 'partial'),
                           ('切换窗口，然后打开设置', 'paused')]:
        session = Session()
        result = run_steps(parse_goal(text), session, None)
        assert result['state'] == expected and result['elapsed_ms'] >= 0
        assert Step('notepad') not in session.calls and len(session.calls) == result['steps'] + 1


def test_new_task_wire_permissions_and_confirmation(client_factory):
    client, requests = client_factory(approval_mode='auto')
    state = client.app.state
    state.presentation, state.native_window_open = 'desktop', True
    state.mouse_learning.available = True
    state.desktop.enabled, state.desktop.driver = True, FakeDesktop()
    current = Session()
    state.computer.session_factory = lambda mouse, guard: current
    session = client.post('/api/sessions').json()['id']
    body = {'session_id': session, 'message': '打开记事本并输入“你好，夏鱼洛”'}
    assert client.post('/api/chat', json=body).status_code == 409
    version = client.post('/api/mouse-control', json={'enabled': True}).json()['generation']
    body.update(mouse_control=True, mouse_generation=version)
    assert client.post('/api/chat', json={**body, 'message': '打开记事本并输入密码'}).status_code == 409
    assert client.post('/api/actions', json={'tool': 'desktop_task', 'arguments': {}, 'session_id': session}).status_code == 403
    result = events(client.post('/api/chat', json=body))
    pending = next(packet['action'] for packet in result if packet['type'] == 'action')
    assert not current.calls
    path = '/api/actions/' + pending['id'] + '/approve'
    reports = events(client.post(path))
    assert current.calls == [Step('notepad'), Step('type', '你好，夏鱼洛')]
    assert next(r['task_result'] for r in reports if 'task_result' in r)['steps'] == 2
    assert client.post(path).status_code == 404
    result = events(client.post('/api/chat', json={**body, 'message': '打开资源管理器'}))
    assert next(r['task_result'] for r in result if 'task_result' in r)['state'] == 'verified'
    assert not requests
    client.post('/api/mouse-control', json={'enabled': False})
    client.post('/api/mouse-control', json={'enabled': True})
    assert client.post('/api/chat', json=body).status_code == 409
    assert client.post('/api/chat', json={**body, 'message': '回到桌面'}).status_code == 409


def test_path_learning_changes_live_selection_without_storing_text(tmp_path):
    storage = TrainingStorage(tmp_path / 'training', location_file=tmp_path / 'location.json')
    learning = MouseLearning(tmp_path, storage, platform='win32')
    first = Button('界面', 'a'*64, 15, 15, 'e'*16, 0)
    correct = Button('菜单', 'b'*64, 45, 45, 'e'*16, 4)
    other = Button('菜单', 'c'*64, 87, 87, 'e'*16, 8)
    learning.source = SimpleNamespace(candidates=lambda name: [correct, other])
    learning.configure(True)
    learning.stop.clear()
    session = WindowsSession.__new__(WindowsSession)
    session.mouse = SimpleNamespace(learning=learning)
    session.previous = first.identity
    session.buttons = SimpleNamespace(find=lambda label: None)
    assert learning.suggest('点击菜单', previous=first.identity) is None
    learning.observe(Button('支付密码', 'd'*64, 2, 3))
    learning.observe(other)
    for _ in range(2):
        learning.observe(first)
        learning.observe(correct)
    assert learning.suggest('点击菜单') is None
    assert session.resolve('菜单', 1) == ((45, 45), correct.identity)
    assert len(learning.records()) == 3
    raw = learning.data.read_text() + learning.routes.read_text()
    assert '菜单' not in raw and '支付' not in raw and 'd'*64 not in raw
    assert json.loads(learning.routes.read_text())[correct.identity]['after'][first.identity] == 2
    learning.configure(False)
    assert learning.suggest('点击菜单', previous=first.identity) is None
    other_file = learning.data.with_name('other-model.bin')
    other_file.write_bytes(b'keep')
    learning.clear()
    assert not learning.records() and other_file.read_bytes() == b'keep'


def test_changed_window_replans_then_stops_without_repeated_clicks():
    from assistant.mouse import MouseControl
    from assistant.tools import Desktop
    desktop = Desktop(False)
    desktop.enabled, desktop.driver = True, FakeDesktop()
    mouse = MouseControl(desktop)
    mouse.set_enabled(True)
    session = WindowsSession.__new__(WindowsSession)
    session.mouse, session.driver = mouse, desktop.driver
    session.gui = SimpleNamespace(GetWindowText=lambda hwnd: 'test')
    session.check = lambda: None
    roots = iter([1, 2, 2])
    session.buttons = SimpleNamespace(_target_window=lambda: next(roots))
    session.watch = SimpleNamespace(pointer=lambda *a: pytest.fail('stale action'), wait=lambda _: None)
    plans = []

    def locate(message, snap):
        plans.append(message)
        return {'action': 'click' if len(plans) == 1 else 'noop', 'x': 30, 'y': 40, 'width': 200, 'height': 120,
                'scroll': 0, 'message': 'test'}

    assert '停止' in session.visual_loop('定位菜单', locate, [])
    assert len(plans) == 2 and '窗口已变化' in plans[-1]
    assert not desktop.snapshots



def test_notepad_retries_read_only_not_input_and_fails_closed_on_focus_change():
    session = WindowsSession.__new__(WindowsSession)
    session.editor = 12
    session.edit_handle = lambda: 15
    session.windows = lambda kind: [12]
    reads = iter([None, '', None, '夏', '夏鱼洛'])
    session.read_editor = lambda hwnd: next(reads)
    typed = []
    session.watch = SimpleNamespace(unicode=lambda text, focused: typed.append(text) if focused() else None)
    session.wait_for = lambda observe, timeout: next((value for _ in range(4) if (value := observe())), None)
    assert session.perform(Step('type', '夏鱼洛')) is None
    assert typed == ['夏鱼洛']
    session.read_editor = lambda hwnd: None
    with pytest.raises(ValueError, match='未能确认记事本为空'):
        session.perform(Step('type', '拒绝'))
    session.read_editor = lambda hwnd: '保留内容'
    with pytest.raises(ValueError, match='不是空白'):
        session.perform(Step('type', '拒绝'))
    with pytest.raises(Paused, match='焦点'):
        session.editor_matches(102, '')
    assert typed == ['夏鱼洛']


@pytest.mark.parametrize('interrupt', [None, 2])
def test_shortcut_holds_alt_and_releases_tab_before_alt_on_takeover(interrupt):
    watch = Takeover.__new__(Takeover)
    watch.check = lambda: None
    events = []
    watch.send = lambda event: events.append((event.payload.key.vk, event.payload.key.flags))

    def wait(seconds):
        if len(events) == interrupt:
            raise Paused('接管')

    watch.wait = wait
    if interrupt:
        with pytest.raises(Paused):
            watch.chord(18, 9)
    else:
        watch.chord(18, 9)
    assert events == [(18, 0), (9, 0), (9, 2), (18, 2)]


def test_shortcut_cannot_count_switcher_overlay_as_success():
    session = WindowsSession.__new__(WindowsSession)
    fronts = iter([1, 1, 99, 2, 1, 2, 2])
    session.gui = SimpleNamespace(GetForegroundWindow=lambda: next(fronts),
                                  IsWindowVisible=lambda h: True, IsIconic=lambda h: False)
    session.windows = lambda kind: [2]
    session.watch = SimpleNamespace(wait=lambda t: None, chord=lambda *args: None)
    results = []

    def observe(switched):
        for _ in range(3):
            results.append(switched())
        return results[-1]

    session.wait_for = observe
    assert session.perform(Step('shortcut', 'alt+tab')) is None
    assert results == [False, False, True]
