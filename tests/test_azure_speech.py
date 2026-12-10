"""Exercise the Xiaoyi REST boundary and native playback with controlled responses."""
from dataclasses import replace
import asyncio
import json
import os
import sys
from threading import Event
from types import SimpleNamespace
from xml.etree import ElementTree

import httpx
import numpy as np
import pytest

from assistant import azure_speech
from assistant.azure_speech import AZURE_VOICE_ID, AzureSpeechConfig, AzureSpeechError, AzureSpeechVoice
from assistant.character_voice import PcmOutput, PlaybackError
from assistant.config import Settings
from assistant.speech import NativeSpeech, _WindowsDriver
from test_speech import Driver


CONFIG = AzureSpeechConfig('eastasia', 'fixture-key')
PCM = np.array([8192, -8192] * 1200, dtype='<i2').tobytes()


class Output:
    def __init__(self):
        self.frames = []
        self.actions = []

    def write(self, samples):
        self.frames.append(samples)

    def stop(self):
        self.actions.append('stop')

    def abort(self):
        self.actions.append('abort')

    def close(self):
        self.actions.append('close')


@pytest.fixture
def output(monkeypatch):
    speaker = Output()
    audio = SimpleNamespace(PortAudioError=type('PortAudioError', (Exception,), {}))
    monkeypatch.setitem(sys.modules, 'sounddevice', audio)
    monkeypatch.setattr(azure_speech, 'open_output', lambda sd, rate, device: PcmOutput(speaker, '测试耳机', rate, 1, 'float32'))
    return speaker


def transport(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(azure_speech.httpx, 'AsyncClient',
                        lambda **options: real(transport=httpx.MockTransport(handler), **options))


def test_azure_credentials_are_local_and_excluded_from_child_environment(tmp_path, monkeypatch):
    monkeypatch.delenv('AZURE_SPEECH_REGION', raising=False)
    monkeypatch.delenv('AZURE_SPEECH_KEY', raising=False)
    monkeypatch.delenv('PYTHON_DOTENV_DISABLED', raising=False)
    path = tmp_path / '.env'
    path.write_text('AZURE_SPEECH_REGION=eastasia\nAZURE_SPEECH_KEY=fixture-key\n', encoding='utf-8')
    settings = Settings.load(path)
    assert settings.azure_speech == CONFIG
    assert 'AZURE_SPEECH_KEY' not in os.environ
    assert 'fixture-key' not in repr(settings.azure_speech)
    assert 'fixture-key' not in repr(settings)


def test_azure_request_uses_exact_voice_and_streams_only_pcm(monkeypatch, output):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=PCM, headers={'Content-Type': 'audio/x-wav'})

    transport(monkeypatch, handler)
    voice = AzureSpeechVoice(CONFIG)
    voice.preferences(198, .5)
    result = voice.speak('好 & <audio>你好</audio>', lambda: False)
    assert len(requests) == 1
    request = requests[0]
    assert request.method == 'POST'
    assert str(request.url) == 'https://eastasia.tts.speech.microsoft.com/cognitiveservices/v1'
    assert request.headers['Ocp-Apim-Subscription-Key'] == CONFIG.key
    assert request.headers['X-Microsoft-OutputFormat'] == 'raw-24khz-16bit-mono-pcm'
    ssml = ElementTree.fromstring(request.content)
    speaker, = ssml
    prosody, = speaker
    assert speaker.attrib == {'name': 'zh-CN-XiaoyiNeural'}
    assert prosody.attrib == {'rate': '+10%'}
    assert prosody.text == '好 & <audio>你好</audio>' and not list(prosody)
    assert output.actions == ['stop', 'close']
    wave = np.frombuffer(b''.join(output.frames), dtype='<f4')
    assert wave.size == len(PCM) // 2
    assert wave.min() == -.125 and wave.max() == .125
    assert result == {'device': '测试耳机', 'sample_rate': 24000, 'channels': 1, 'frames': len(PCM) // 2}


def test_azure_silence_does_not_count_as_playback(monkeypatch, output):
    transport(monkeypatch, lambda _: httpx.Response(200, content=bytes(len(PCM)),
                                                   headers={'Content-Type': 'audio/x-wav'}))
    with pytest.raises(PlaybackError, match='没有产生可听的音频'):
        AzureSpeechVoice(CONFIG).speak('测试语音。', lambda: False)
    assert output.actions == ['abort', 'close']


@pytest.mark.parametrize(('status', 'explanation'), [(302, 'HTTP 302'), (401, '鉴权失败'),
    (403, '鉴权失败'), (429, '额度'), (504, '超时')])
def test_azure_errors_never_retry_redirect_or_include_response_details(monkeypatch, status, explanation):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(status, content=b'private service diagnostic fixture-key',
                              headers={'Location': 'https://unrelated.invalid/speech'})

    transport(monkeypatch, handler)
    with pytest.raises(AzureSpeechError, match=explanation) as exc:
        AzureSpeechVoice(CONFIG).speak('你好', lambda: False)
    assert calls == ['eastasia.tts.speech.microsoft.com']
    assert 'fixture-key' not in str(exc.value) and 'private service diagnostic' not in str(exc.value)


@pytest.mark.parametrize('region', ['', 'eastasia.invalid', 'eastasia/anything'])
def test_azure_missing_or_invalid_config_never_sends(monkeypatch, region):
    transport(monkeypatch, lambda request: pytest.fail('invalid configuration attempted a request'))
    with pytest.raises(AzureSpeechError, match='地区|AZURE_SPEECH_REGION'):
        AzureSpeechVoice(replace(CONFIG, region=region)).speak('你好', lambda: False)


def make_speech(tmp_path, monkeypatch, local, config=CONFIG):
    local.preferences = lambda *_: None
    speak = local.speak
    local.speak = lambda text, cancelled, *, output_id, begin_output: speak(text, cancelled) if begin_output() else None
    monkeypatch.setattr('assistant.speech.CHARACTER_VOICE_DIR', tmp_path / 'absent-bundled-model')
    monkeypatch.setattr('assistant.speech._SystemDriver', lambda: local)
    result = NativeSpeech(tmp_path, platform='win32', driver_factory=lambda: _WindowsDriver(config), azure=config)
    assert result.ready.wait(3)
    return result


def test_new_install_uses_local_voice_until_xiaoyi_is_explicitly_selected(tmp_path, monkeypatch, output):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=PCM, headers={'Content-Type': 'audio/x-wav'})

    transport(monkeypatch, handler)
    local = Driver()
    speaker = make_speech(tmp_path, monkeypatch, local)
    try:
        assert speaker.status()['engine'] == 'system'
        assert speaker.status()['azure_speech']['ready']
        assert CONFIG.key not in json.dumps(speaker.status())
        with pytest.raises(ValueError, match='确认启用'):
            speaker.configure(True, AZURE_VOICE_ID)
        assert not speaker.path.exists()
        ticket = speaker.say('本机默认朗读。')
        assert ticket.done.wait(3) and not ticket.error
        assert local.started.get(timeout=1) == '本机默认朗读。'
        assert not requests
        state = speaker.configure(True, AZURE_VOICE_ID, confirm_azure=True)
        assert state['engine'] == 'azure'
        assert not requests
        ticket = speaker.say('用微软晓伊。', expected_generation=state['generation'])
        assert ticket.done.wait(3) and not ticket.error
        assert len(requests) == 1 and output.actions == ['stop', 'close']
        assert json.loads(speaker.path.read_text(encoding='utf-8'))['voice_id'] == AZURE_VOICE_ID
    finally:
        speaker.close()


def test_missing_credentials_after_restart_do_not_switch_the_selected_voice(tmp_path, monkeypatch):
    (tmp_path / 'speech.json').write_text(json.dumps({'schema': 1, 'enabled': True, 'voice_id': AZURE_VOICE_ID}))
    local = Driver()
    speaker = make_speech(tmp_path, monkeypatch, local, AzureSpeechConfig())
    try:
        assert speaker.status()['voice_id'] == AZURE_VOICE_ID
        assert not speaker.status()['azure_speech']['ready']
        with pytest.raises(ValueError, match='AZURE_SPEECH_KEY'):
            speaker.say('待朗读文本')
        assert local.started.empty()
        speaker.configure(False)
        speaker.configure(True, 'local-zh')
        ticket = speaker.say('切换回本机声音。')
        assert ticket.done.wait(3) and not ticket.error
    finally:
        speaker.close()


def test_native_stop_cancels_waiting_for_azure_without_playing(tmp_path, monkeypatch, output):
    started, disconnected = Event(), Event()

    async def handler(request):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            disconnected.set()
            raise

    transport(monkeypatch, handler)
    local = Driver()
    speaker = make_speech(tmp_path, monkeypatch, local)
    try:
        speaker.configure(True, AZURE_VOICE_ID, confirm_azure=True)
        ticket = speaker.say('等待 Azure 响应。')
        assert started.wait(3)
        speaker.stop()
        assert disconnected.wait(2) and ticket.done.wait(2)
        assert ticket.cancelled and not ticket.error and not output.frames
    finally:
        speaker.close()


def test_azure_consent_requires_the_native_window_and_is_passed_to_speech(client_factory):
    client, _ = client_factory()
    configurations = []
    stub = SimpleNamespace(configure=lambda *args, **kwargs: configurations.append((args, kwargs)),
                           status=lambda: {'available': True})
    client.app.state.speech = stub
    body = {'enabled': True, 'voice_id': AZURE_VOICE_ID, 'confirm_azure': True}
    assert client.post('/api/speech', json=body).status_code == 403
    client.app.state.native_window_open = True
    assert client.post('/api/speech', json=body, headers={'x-xiayuluo-voice-device': 'phone:fixture'}).status_code == 403
    assert not configurations
    assert client.post('/api/speech', json=body).status_code == 200
    assert configurations == [((True, AZURE_VOICE_ID), {'confirm_azure': True})]
