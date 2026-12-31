import json
from threading import Event
from time import monotonic, sleep

from assistant.mouse_learning import Button, MouseLearning
from assistant.training_storage import TrainingStorage


class DemonstratedButtons:
    def __init__(self):
        self.button = Button('设置', 'a' * 64, 30, 40)
        self.events = None
        self.started = Event()

    def watch(self, events, stop, ready):
        self.events = events
        ready(123)
        self.started.set()
        stop.wait(4)

    def quit(self, _):
        pass

    def observe(self, point, foreground):
        if foreground == 7 and point == (30, 40):
            return self.button

    def find(self, label):
        if self.button and self.button.label == label:
            return self.button


def test_mouse_demonstrations_are_local_persisted_and_pause_across_restart(tmp_path):
    source = DemonstratedButtons()
    training = TrainingStorage(tmp_path / 'training', location_file=tmp_path / 'training-location.json')

    def create():
        return MouseLearning(tmp_path, training, platform='win32', source=lambda: source)

    learning = create()
    try:
        learning.sync(False)
        assert not learning.status()['active'] and not training.root.exists()
        learning.sync(True)
        assert not learning.status()['active'] and not learning.enabled
        learning.configure(True)
        learning.sync(True)
        assert source.started.wait(2) and learning.status()['active']
        assert learning.suggest('点击屏幕上的设置按钮') is None
        source.events.put(((30, 40), 7))
        deadline = monotonic() + 3
        while learning.status()['samples'] == 0 and monotonic() < deadline:
            sleep(.01)
        assert learning.status()['targets'] == learning.status()['samples'] == 1
        assert json.loads(learning.data.read_text(encoding='utf-8')) == {source.button.identity: 1}
        assert learning.suggest('请帮我点击当前窗口的「设置」按钮。') == source.button
        assert learning.suggest('右击设置') is None
        source.button = Button('设置', 'b' * 64, 30, 40)
        assert learning.suggest('点击设置') is None
    finally:
        learning.close()

    source.started.clear()
    fresh = create()
    try:
        fresh.sync(True)
        assert source.started.wait(2)
        source.button = Button('设置', 'a' * 64, 50, 60)
        assert fresh.suggest('点击设置') == source.button
        assert fresh.configure(False)['active'] is False
        assert fresh.suggest('点击设置') is None
        paused = create().status()
        assert paused['enabled'] is False and paused['targets'] == 1
        assert json.loads(fresh.data.read_text(encoding='utf-8')) == {source.button.identity: 1}
    finally:
        fresh.close()


def test_packaged_learning_probe_requires_consent_and_keeps_control_disabled(client_factory, tmp_path):
    from tools.smoke_windows_pet import verify_mouse_learning

    client, requests = client_factory()
    state = client.app.state
    training = TrainingStorage(tmp_path / 'training', location_file=tmp_path / 'location.json')
    source = DemonstratedButtons()
    state.mouse_learning = MouseLearning(tmp_path, training, platform='win32', source=lambda: source)
    state.presentation, state.native_window_open = 'desktop', True
    assert verify_mouse_learning(client) == {'off_by_default': True, 'started': True, 'paused': True,
                                             'execution_off': True}
    assert not requests and source.started.is_set()
    assert not state.mouse_control.status()['enabled']
    assert not MouseLearning(tmp_path, training, platform='win32').enabled
