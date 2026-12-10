"""Older clients cannot reactivate removed desktop playback."""
import pytest

from assistant.config import Settings
from test_mobile import pair, phone


RETIRED_ROUTES = [
    ('post', '/api/speech', {'enabled': True, 'voice_id': 'azure-speech-xiaoyi', 'confirm_azure': True}),
    ('post', '/api/speech/stop', {}),
    ('get', '/api/speech/voices', None),
    ('get', '/api/speech/outputs', None),
    ('post', '/api/speech/output', {'device': None}),
    ('post', '/api/speech/speak', {'text': '旧版文字', 'generation': 0}),
    ('post', '/api/speech/preview', {'generation': 0}),
    ('post', '/api/speech/output-test', {'generation': 0}),
]


def test_desktop_ignores_old_enabled_voice_profile_and_retired_requests(client_factory, tmp_path):
    old_profile = tmp_path / 'speech.json'
    old_profile.write_text('{"schema":1,"enabled":true,"voice_id":"azure-speech-xiaoyi"}')
    original = old_profile.read_bytes()
    client, records = client_factory()
    client.app.state.presentation = 'desktop'
    client.app.state.native_window_open = True
    status = client.get('/api/speech').raise_for_status().json()
    assert not status['available'] and not status['enabled'] and not status['speaking']
    assert status['voices'] == []
    for method, path, body in RETIRED_ROUTES:
        kwargs = {'json': body} if method == 'post' else {}
        assert getattr(client, method)(path, **kwargs).status_code == 410
    assert not records and old_profile.read_bytes() == original


@pytest.mark.parametrize('method,path,body', [('get', '/api/speech', None), *RETIRED_ROUTES])
def test_old_speech_endpoints_keep_local_auth_and_reject_phone_access(client_factory, tmp_path, method, path, body):
    client, records = client_factory(settings=Settings(api_key='fixture', chat_provider='api', data_dir=str(tmp_path),
                                                      mobile_enabled=True))
    kwargs = {'json': body} if method == 'post' else {}
    request = getattr(client, method)
    assert request(path, headers={'X-Assistant-Token': ''}, **kwargs).status_code == 403
    assert request(path, headers={'X-Xiayuluo-Voice-Device': 'phone:fixture'}, **kwargs).status_code == 403
    headers = phone(client, pair(client)['token'])
    assert request('https://phone.example/mobile/v1/' + path.removeprefix('/api/'), headers=headers,
                   **kwargs).status_code == 403
    assert not records


def test_legacy_voice_credentials_stay_out_of_child_processes(tmp_path, monkeypatch):
    import os

    monkeypatch.delenv('AZURE_SPEECH_REGION', raising=False)
    monkeypatch.delenv('AZURE_SPEECH_KEY', raising=False)
    legacy = tmp_path / '.env'
    legacy.write_text('AZURE_SPEECH_REGION=eastasia\nAZURE_SPEECH_KEY=old-fixture-key\n')
    config = Settings.load(legacy)
    assert 'AZURE_SPEECH_REGION' not in os.environ and 'AZURE_SPEECH_KEY' not in os.environ
    assert 'old-fixture-key' not in repr(config)
