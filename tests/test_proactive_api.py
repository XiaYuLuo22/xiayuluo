"""Local observation/greeting grants never leak through the paired gateway."""
import asyncio
import time
from types import SimpleNamespace

import pytest

from assistant.config import Settings
from conftest import events
from test_mobile import pair, phone


def enable_fixture(client):
    app = client.app
    app.state.native_window_open = True
    app.state.desktop.available = lambda: (True, '')
    observer = app.state.proactive
    observer.screen.platform = 'win32'
    observer.screen.enabled = True
    return observer


def request_native_launch(client):
    client.app.state.presentation = 'desktop'
    client.app.state.native_window_open = True
    client.app.state.native_startup_requested = True


def claim_startup_greeting(client):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        result = client.post('/api/greeting').raise_for_status()
        if not result.json()['pending']:
            return result.json()
        time.sleep(.04)
    pytest.fail('The startup greeting never resolved.')


def test_observation_off_by_default_and_unavailable_in_headless(client_factory):
    client, records = client_factory()
    state = client.get('/api/proactive').json()
    assert not state['enabled'] and not state['available']
    assert state['max_analyses_per_hour'] == 60
    assert state['max_notices_per_hour'] == 60
    assert state['cadence'] == 'event-driven'
    assert state['fixed_speech_interval'] is False
    assert state['all_activity_visible'] is False
    assert client.post('/api/proactive', json={'enabled': True}).status_code == 409
    assert client.get('/api/proactive/events').json()['events'] == []
    assert not records and not client.app.state.mouse_control.enabled
    assert client.post('/api/greeting').json() == {'greeting': None, 'pending': False}


@pytest.mark.parametrize('path,method,body', [('/api/proactive', 'get', None),
    ('/api/proactive', 'post', {'enabled': True}), ('/api/proactive/events', 'get', None),
    ('/api/greeting', 'post', {})])
def test_attention_routes_require_local_auth(client_factory, path, method, body):
    client, _ = client_factory()
    enable_fixture(client)
    kwargs = {'json': body} if method == 'post' else {}
    assert getattr(client, method)(path, headers={'X-Assistant-Token': ''}, **kwargs).status_code == 403


@pytest.mark.parametrize('body', [{'enabled': 'true'}, {'enabled': 1}, {'enabled': True, 'interval': 1},
    {'enabled': True, 'provider': 'unknown'}])
def test_observation_payload_is_strict(client_factory, body):
    client, _ = client_factory()
    enable_fixture(client)
    assert client.post('/api/proactive', json=body).status_code == 422


def test_observer_grant_separate_from_mouse_and_provider_does_not_fallback(client_factory):
    client, records = client_factory()
    observer = enable_fixture(client)
    original = observer.generation
    state = client.post('/api/proactive', json={'enabled': True, 'provider': 'codex'}).json()
    assert state['enabled'] and state['provider'] == 'codex'
    assert state['generation'] > original
    assert not client.app.state.mouse_control.enabled
    assert client.app.state.desktop.snapshots == {}
    assert not records
    assert client.get('/api/proactive').json()['provider'] == 'codex'
    client.app.state.updating = True
    assert client.post('/api/proactive', json={'enabled': True}).status_code == 409
    assert client.post('/api/proactive', json={'enabled': False}).status_code == 200


def test_non_windows_native_window_cannot_claim_observation(client_factory):
    client, _ = client_factory()
    client.app.state.native_window_open = True
    client.app.state.desktop.available = lambda: (True, '')
    client.app.state.proactive.screen.platform = 'darwin'
    assert client.post('/api/proactive', json={'enabled': True}).status_code == 409


@pytest.mark.parametrize('method,path,body', [('get', 'proactive', None),
    ('post', 'proactive', {'enabled': True}), ('get', 'proactive/events', None),
    ('post', 'greeting', {})])
def test_phone_cannot_access_observation_or_make_desktop_greet(client_factory, tmp_path, method, path, body):
    client, _ = client_factory(settings=Settings(api_key='fixture', chat_provider='api', data_dir=str(tmp_path), mobile_enabled=True))
    enable_fixture(client)
    headers = phone(client, pair(client)['token'])
    kwargs = {'json': body} if method == 'post' else {}
    assert getattr(client, method)('https://phone.example/mobile/v1/' + path, headers=headers,
                                    **kwargs).status_code == 403
    assert getattr(client, method)('/api/' + path, headers={'X-Xiayuluo-Voice-Device': 'phone:fixture'},
                                    **kwargs).status_code == 403
    assert not client.app.state.proactive.enabled


def test_native_text_greeting_claimed_once_and_never_saved(client_factory):
    client, records = client_factory()
    client.app.state.presentation = 'desktop'
    assert client.post('/api/greeting').json()['pending']
    request_native_launch(client)
    greeting = claim_startup_greeting(client)
    assert greeting['greeting']['id'] == 'startup' and not greeting['pending']
    assert greeting['greeting']['message'] in {'早呀，见到你啦。', '嗨，回来啦。', '晚上好呀，回来啦。'}
    assert client.get('/api/greeting').json()['phase'] == 'text'
    assert client.post('/api/greeting').json() == {'greeting': None, 'pending': False}
    assert not records and client.get('/api/sessions').json() == []
    assert client.get('/api/memories').json()['items'] == []


def test_greeting_waits_for_update_startup_gate(client_factory):
    client, _ = client_factory()
    client.app.state.updating = True
    request_native_launch(client)
    assert client.post('/api/greeting').json() == {'greeting': None, 'pending': False}
    assert client.get('/api/greeting').json()['phase'] == 'waiting'
    client.app.state.updating = False
    assert claim_startup_greeting(client)['greeting']['id'] == 'startup'


def test_user_question_suppresses_delayed_startup_greeting(client_factory):
    client, _ = client_factory()
    session = client.post('/api/sessions').json()['id']
    assert events(client.post('/api/chat', json={'session_id': session, 'message': '你好'}))[-1]['type'] == 'done'
    request_native_launch(client)
    assert not client.post('/api/greeting').json()['greeting']


def test_companion_style_learns_from_native_text_chat_only(client_factory):
    client, _ = client_factory()
    session = client.post('/api/sessions').json()['id']
    lines = ('我回来啦！', '今天挺开心呀。', '待会儿再聊两句吧。')
    app = client.app
    for text in lines:
        assert events(client.post('/api/chat', json={'session_id': session, 'message': text}))[-1]['type'] == 'done'
    assert app.state.memory.companion_style() is None

    request_native_launch(client)
    app.state.resize_desktop_pet = lambda *_: None
    for text in lines:
        assert events(client.post('/api/chat', json={'session_id': session, 'message': text}))[-1]['type'] == 'done'
    learned = {'length': '偏短', 'tone': '轻松，偶尔带语气词'}
    assert app.state.memory.companion_style() == learned
    assert client.delete(f'/api/sessions/{session}').json()['deleted']
    assert app.state.memory.companion_style() == learned


def test_new_chat_awaits_background_lock_cleanup_before_codex(client_factory):
    client, _ = client_factory()
    observer = enable_fixture(client)
    observer.set_enabled(True)
    lock = client.app.state.codex.lock
    cleanup = []

    async def background():
        async with lock:
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(.05)
                cleanup.append('released')

    async def launch():
        observer.task = asyncio.create_task(background())
        await asyncio.sleep(0)

    client.portal.call(launch)
    assert lock.locked()
    session = client.post('/api/sessions').json()['id']
    result = events(client.post('/api/chat', json={'session_id': session, 'message': '你好'}))
    assert result[-1]['type'] == 'done'
    assert cleanup == ['released'] and not lock.locked()
    assert observer.enabled


def test_transient_events_not_chat_memory_and_off_clears(client_factory):
    client, records = client_factory()
    observer = enable_fixture(client)
    now = [0]
    observer.clock, observer.random = lambda: now[0], lambda: 0
    observer.capture = lambda: {'width': 80, 'height': 80, 'png': b'fixture', 'fingerprint': 'new'}

    async def plan(*args):
        return {'kind': 'question', 'message': '需要我帮你检查这个问题吗？'}

    observer.planner = SimpleNamespace(plan=plan)
    assert client.post('/api/proactive', json={'enabled': True}).status_code == 200
    now[0] = 121
    client.portal.call(observer.tick)
    result = client.get('/api/proactive/events?after=0').json()
    assert result['events'][0]['kind'] == 'question' and result['cursor'] == 1
    assert client.get('/api/proactive/events?after=1').json()['events'] == []
    assert client.get('/api/proactive/events?after=-1').status_code == 422
    assert not records and client.get('/api/sessions').json() == []
    assert client.get('/api/memories').json()['items'] == []
    assert client.post('/api/proactive', json={'enabled': False}).status_code == 200
    assert client.get('/api/proactive/events').json()['events'] == []


def test_greeting_and_observation_request_schemas_cannot_change_other_permissions(client_factory):
    client, _ = client_factory()
    assert client.post('/api/proactive', json={'enabled': True, 'mouse_control': True}).status_code == 422
    assert not client.app.state.mouse_control.enabled
