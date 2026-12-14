import asyncio
import json
import os
import sys
from queue import Queue
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest

from assistant.breeze_speech import BreezeError, BreezeSpeech, LOCAL_PREVIEW, PREVIEW, VOICE_ID, VOICE_URL, synthesize
from assistant.config import Settings
from assistant.local_speech import VOICE_ID as LOCAL_VOICE_ID
from assistant.voice import DesktopVoice
from conftest import events
from test_mobile import pair, phone


PCM = b'\x80\x02' * 480
PATH = '/api/breeze-speech'


def provider(calls):
    def send(request):
        assert request.method == 'POST' and str(request.url.copy_with(query=None)) == VOICE_URL
        assert list(request.url.params.items()) == [('output_format', 'pcm')]
        assert request.headers['xi-api-key'] == 'brz_fixture'
        body = json.loads(request.content)
        assert set(body) == {'text', 'language_code'} and body['language_code'] == 'zh'
        calls.append(body['text'])
        return httpx.Response(200, headers={'Content-Type': 'audio/pcm'}, content=PCM)
    return httpx.MockTransport(send)


@pytest.mark.asyncio
@pytest.mark.parametrize('status, media, pcm, detail', [(401, 'application/json', b'{}', '拒绝了 API Key'),
    (429, 'application/json', b'{}', '额度或调用频率'), (302, 'text/html', b'', 'HTTP 302'),
    (200, 'text/html', b'<html>', '非 PCM'), (200, 'audio/pcm', b'\x00', '不完整')])
async def test_breeze_errors_do_not_use_provider_body_or_redirect(status, media, pcm, detail):
    calls = []

    def send(request):
        calls.append(request.url.host)
        return httpx.Response(status, headers={'Content-Type': media, 'Location': 'https://untrusted.example/return'},
                              content=pcm)

    with pytest.raises(BreezeError, match=detail):
        await synthesize('试听', 'brz_fixture', transport=httpx.MockTransport(send))
    assert calls == ['api.breeze.blue']


def wait_for_playback(client):
    deadline = monotonic() + 4
    while monotonic() < deadline:
        status = client.get(PATH).raise_for_status().json()
        if not status['busy']:
            return status
        sleep(.02)
    raise AssertionError('Playback did not finish.')


def test_native_preview_enable_greeting_and_reply_use_only_the_selected_voice(client_factory, tmp_path):
    previous = tmp_path / 'speech.json'
    previous.write_text('{"schema":1,"enabled":true,"voice_id":"azure-speech-xiaoyi"}')
    original = previous.read_bytes()
    client, _ = client_factory(settings=Settings(api_key='fixture', chat_provider='api', data_dir=str(tmp_path),
                                                 breeze_api_key='brz_fixture'))
    app = client.app
    speech = app.state.breeze_speech
    speech.platform = 'win32'
    calls, played, gating = [], [], []
    speech.transport = provider(calls)
    speech.begin_output = lambda source: gating.append(source) or True
    speech.end_output = lambda: gating.append('resume')

    def play(pcm, output_id, cancelled):
        assert pcm == PCM and output_id is None and not cancelled()
        played.append(pcm)
        return {'device': 'Fixture Speakers', 'sample_rate': 24000, 'channels': 1, 'frames': 480}

    speech.player = play
    assert client.post(PATH + '/preview', json={'confirm': True}).status_code == 409
    app.state.presentation, app.state.native_window_open = 'desktop', True
    client.post(PATH + '/voice', json={'voice_source': 'breeze'}).raise_for_status()
    status = client.get(PATH).json()
    assert status['voice_id'] == VOICE_ID and status['key_ready'] and not status['enabled']
    assert 'brz_fixture' not in json.dumps(status)
    assert client.post(PATH, json={'enabled': True}).status_code == 409
    assert client.post(PATH + '/preview', json={'confirm': False}).status_code == 409
    assert not calls
    client.post(PATH + '/preview', json={'confirm': True}).raise_for_status()
    assert wait_for_playback(client)['output']['device'] == 'Fixture Speakers'
    assert calls == [PREVIEW] and gating == ['preview', 'resume']
    client.post(PATH, json={'enabled': True, 'confirm': True}).raise_for_status()
    app.state.native_startup_requested = True
    deadline = monotonic() + 3
    while app.state.startup_greeting is None and monotonic() < deadline:
        sleep(.04)
    assert wait_for_playback(client)['output']['device'] == 'Fixture Speakers'
    assert calls[-1] == app.state.startup_greeting['message']
    session = client.post('/api/sessions').json()['id']
    response = client.post('/api/chat', json={'session_id': session, 'message': '今天天气不错'})
    assert events(response)[-1]['type'] == 'done'
    assert wait_for_playback(client)['output']['device'] == 'Fixture Speakers'
    assert calls == [PREVIEW, app.state.startup_greeting['message'], '你好，一起开始吧。']
    assert len(played) == 3 and gating == ['preview', 'resume', 'greeting', 'resume', 'chat', 'resume']
    assert previous.read_bytes() == original
    assert json.loads((tmp_path / 'breeze-speech.json').read_text()) == {
        'schema': 2, 'enabled': True, 'device': None, 'voice_source': 'breeze'}


def test_breeze_preview_rejects_phone_and_missing_credentials_but_local_tone_works(client_factory, tmp_path):
    client, _ = client_factory(settings=Settings(data_dir=str(tmp_path), mobile_enabled=True))
    app = client.app
    app.state.presentation, app.state.native_window_open = 'desktop', True
    speech = app.state.breeze_speech
    speech.platform = 'win32'
    client.post(PATH + '/voice', json={'voice_source': 'breeze'}).raise_for_status()
    tones = []

    def play(data, device, cancelled):
        assert data is None
        tones.append(True)
        return {'device': 'Test Speakers', 'frames': 9600}

    speech.player = play
    assert client.get(PATH, headers={'X-Assistant-Token': ''}).status_code == 403
    assert client.post(PATH + '/preview', json={'confirm': True},
                       headers={'X-Xiayuluo-Voice-Device': 'phone:fixture'}).status_code == 403
    mobile = phone(client, pair(client)['token'])
    assert client.get('https://phone.example/mobile/v1/breeze-speech', headers=mobile).status_code == 403
    assert 'BREEZE_API_KEY' in client.post(PATH + '/preview', json={'confirm': True}).json()['detail']
    client.post(PATH + '/output-test').raise_for_status()
    status = wait_for_playback(client)
    assert status['output']['frames'] == 9600 and tones == [True]
    assert '三声测试音' in status['message'] and 'BREEZE_API_KEY' in status['key_issue']


def test_bundled_voice_migrates_the_output_and_plays_without_a_key(client_factory, tmp_path, monkeypatch):
    import numpy as np

    rendered = []
    def segments(text, cancelled):
        rendered.append(text)
        yield np.array([.08] * 480, dtype=np.float32)

    monkeypatch.setattr('assistant.server.LocalVoice', lambda: SimpleNamespace(available=True, segments=segments))
    output_id = 'f' * 24
    original = json.dumps({'schema': 1, 'enabled': True, 'device': output_id}).encode()
    profile = tmp_path / 'breeze-speech.json'
    profile.write_bytes(original)
    client, _ = client_factory()
    app = client.app
    app.state.presentation, app.state.native_window_open = 'desktop', True
    speech = app.state.breeze_speech
    speech.platform = 'win32'
    speech.transport = httpx.MockTransport(lambda _: pytest.fail('Local playback accessed an online provider'))

    def play(samples, device, cancelled):
        assert device == output_id and not cancelled()
        waveform, = samples
        return {'device': 'Fixture headphones', 'frames': len(waveform)}

    speech.player = play
    status = client.get(PATH).json()
    assert status['voice_id'] == LOCAL_VOICE_ID and status['voice_ready'] and status['enabled'] and not status['key_ready']
    assert status['output_id'] == output_id and profile.read_bytes() == original
    client.post(PATH + '/preview', json={}).raise_for_status()
    result = wait_for_playback(client)
    assert result['output']['frames'] == 480 and result['rendered'] == {'frames': 480, 'sample_rate': 24000}
    assert rendered == [LOCAL_PREVIEW]
    app.state.native_startup_requested = True
    deadline = monotonic() + 3
    while app.state.startup_greeting is None and monotonic() < deadline:
        sleep(.04)
    wait_for_playback(client)
    assert rendered[-1] == app.state.startup_greeting['message']
    switched = client.post(PATH + '/voice', json={'voice_source': 'breeze'}).raise_for_status().json()
    assert switched['voice_id'] == VOICE_ID and not switched['enabled']
    assert client.post(PATH, json={'enabled': True, 'confirm': True}).status_code == 409
    local = client.post(PATH + '/voice', json={'voice_source': 'local'}).raise_for_status().json()
    assert local['voice_ready'] and not local['enabled']
    assert client.post(PATH, json={'enabled': True}).raise_for_status().json()['enabled']
    assert profile.exists() and json.loads(profile.read_text())['voice_source'] == 'local'


def test_save_breeze_key_locally_without_restarting_or_enabling_speech(client_factory, tmp_path, monkeypatch):
    client, _ = client_factory(settings=Settings(data_dir=str(tmp_path), breeze_api_key='brz_from_env'))
    app = client.app
    speech = app.state.breeze_speech
    speech.platform = 'win32'
    key, blob = 'brz_local_secret_fixture', b'fixture-dpapi-blob'

    def protect(data, description, entropy, reserved, prompt, flags):
        assert flags == 1 and data == key.encode('ascii')
        return blob

    def unprotect(data, entropy, reserved, prompt, flags):
        assert flags == 1 and data == blob
        return None, key.encode('ascii')

    monkeypatch.setitem(sys.modules, 'win32crypt', SimpleNamespace(CryptProtectData=protect, CryptUnprotectData=unprotect))
    path = PATH + '/credential'
    assert client.post(path, json={'api_key': key}).status_code == 409
    app.state.presentation, app.state.native_window_open = 'desktop', True
    client.post(PATH + '/voice', json={'voice_source': 'breeze'}).raise_for_status()
    assert client.post(path, json={'api_key': key}, headers={'X-Assistant-Token': ''}).status_code == 403
    assert client.post(path, json={'api_key': key}, headers={'X-Xiayuluo-Voice-Device': 'phone:test'}).status_code == 403
    malformed = 'invalid-private-key-fixture'
    error = client.post(path, json={'api_key': malformed})
    assert error.status_code == 409 and malformed not in error.text
    assert client.post(path, content=b'x' * 2049).status_code == 413
    client.post(PATH, json={'enabled': True, 'confirm': True}).raise_for_status()
    saved = client.post(path, json={'api_key': f' {key} '}).raise_for_status()
    assert saved.json()['key_ready'] and not saved.json()['enabled'] and key not in saved.text
    assert speech.key_path.read_bytes() == blob

    def send(request):
        assert request.headers['xi-api-key'] == key and json.loads(request.content)['text'] == PREVIEW
        return httpx.Response(200, headers={'Content-Type': 'audio/pcm'}, content=PCM)

    speech.transport = httpx.MockTransport(send)
    speech.player = lambda pcm, *_: {'device': 'Fixture output', 'frames': len(pcm) // 2}
    client.post(PATH + '/preview', json={'confirm': True}).raise_for_status()
    assert wait_for_playback(client)['output']['frames'] == len(PCM) // 2
    restarted = BreezeSpeech(tmp_path, '', ready=lambda: True, begin_output=lambda _: True,
                             end_output=lambda: None, platform='win32')
    assert restarted.key_ready and not restarted.enabled
    speech.key_path.write_bytes(b'')
    invalid = BreezeSpeech(tmp_path, 'brz_from_env', ready=lambda: True, begin_output=lambda _: True,
                           end_output=lambda: None, platform='win32')
    assert not invalid.key_ready and '重新保存' in invalid.key_issue

    opened = []
    monkeypatch.setattr(os, 'startfile', opened.append, raising=False)
    assert client.post(PATH + '/volume-mixer', headers={'X-Xiayuluo-Voice-Device': 'phone:test'}).status_code == 403
    assert client.post(PATH + '/volume-mixer').raise_for_status().json() == {'opened': True}
    assert opened == ['ms-settings:apps-volume']


def test_local_test_tone_has_three_audible_pulses(monkeypatch):
    import numpy as np
    from assistant import speech_output

    def play(segments, rate, cancelled, *, output_id, begin_output):
        audio, = segments
        assert output_id == 'selected' and rate == 24000
        assert len(audio) == rate * 22 // 10
        for start in (0, rate * 8 // 10, rate * 16 // 10):
            pulse = audio[start:start + rate * 6 // 10]
            assert np.max(np.abs(pulse)) == pytest.approx(.40, abs=.001)
            assert pulse[0] == pulse[-1] == 0
        for start in (rate * 6 // 10, rate * 14 // 10):
            assert not np.any(audio[start:start + rate // 5])
        return {'frames': len(audio)}

    monkeypatch.setattr(speech_output, 'play_pcm', play)
    assert speech_output.play_test_tone(1.0, lambda: False, output_id='selected')['frames'] == 52800


@pytest.mark.asyncio
async def test_stop_during_synthesis_discards_audio_and_stale_reply(tmp_path):
    began, closed = asyncio.Event(), asyncio.Event()

    class DelayedAudio(httpx.AsyncByteStream):
        async def __aiter__(self):
            began.set()
            await asyncio.Event().wait()
            yield PCM

        async def aclose(self):
            closed.set()

    speech = BreezeSpeech(tmp_path, 'brz_fixture', ready=lambda: True, begin_output=lambda _: pytest.fail('unexpected audio'),
                          end_output=lambda: None, platform='win32', transport=httpx.MockTransport(lambda _: httpx.Response(
                              200, headers={'Content-Type': 'audio/pcm'}, stream=DelayedAudio())))
    await speech.configure(True, confirm=True)
    current = speech.generation
    speech.say('来聊聊天', source='chat', generation=current)
    await asyncio.wait_for(began.wait(), 2)
    await asyncio.wait_for(speech.stop(), 2)
    assert closed.is_set() and not speech.status()['busy']
    speech.say('过期的回复', source='chat', generation=current)
    assert not speech.status()['busy']


def test_voice_does_not_interrupt_a_phrase_or_diagnostic_and_gates_echo():
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture')
    voice.thread = SimpleNamespace(is_alive=lambda: True)
    voice.phase = 'listening'
    voice.capture['utterance_active'] = True
    assert not voice.begin_playback('companion')
    voice.capture['utterance_active'] = False
    voice.diagnostic = True
    assert not voice.begin_playback('preview')
    voice.diagnostic = False
    assert voice.begin_playback('greeting')
    assert voice.playback_active.is_set() and voice.playback_generation == 1
    voice.end_playback()
    assert not voice.playback_active.is_set()


def test_recognition_discards_queued_playback_then_resumes():
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='win32')
    samples = Queue()
    heard = []

    class Phrase:
        duration, partial = 0, ''

        def reset(self):
            pass

        def feed(self, audio, *, dbfs):
            heard.append(audio)
            voice.stop_event.set()
            return None

    assert voice.begin_playback('preview')
    device = {'name': 'Fixture Mic', 'sample_rate': 16000, 'channels': 1, 'dtype': 'int16'}
    listener = Thread(target=voice._listen, args=(samples, Event(), object(), device, Phrase(), None))
    listener.start()
    try:
        deadline = monotonic() + 2
        while voice.phase != 'speaking' and monotonic() < deadline:
            sleep(.01)
        assert voice.phase == 'speaking'
        samples.put(b'\x02\x01' * 320)
        voice.end_playback()
        deadline = monotonic() + 2
        while voice.phase == 'speaking' and monotonic() < deadline:
            sleep(.01)
        next_frame = b'\x04\x03' * 320
        samples.put(next_frame)
        listener.join(2)
        assert heard == [next_frame]
    finally:
        voice.stop_event.set()
        voice.end_playback()
        listener.join(2)


def test_breeze_key_from_local_configuration_is_private(tmp_path, monkeypatch):
    from assistant.tools import Codex, CodexChat

    monkeypatch.delenv('BREEZE_API_KEY', raising=False)
    path = tmp_path / '.env'
    path.write_text('BREEZE_API_KEY=brz_private_fixture\n', encoding='utf-8')
    settings = Settings.load(path)
    assert settings.breeze_api_key == 'brz_private_fixture'
    assert 'brz_private_fixture' not in repr(settings) and 'BREEZE_API_KEY' not in os.environ
    monkeypatch.setenv('BREEZE_API_KEY', 'brz_private_fixture')
    assert 'BREEZE_API_KEY' not in Codex(settings).execution_environment()
    assert 'BREEZE_API_KEY' not in CodexChat(settings).execution_environment()
