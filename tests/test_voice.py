import json
from contextlib import nullcontext
from importlib.machinery import ModuleSpec
from pathlib import Path
import sys
import time
import zipfile
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest

from assistant.voice import ConversationGate, DesktopVoice, VOICE_ENDPOINT_MS, WakeGate
from assistant.voice_audio import FRAME_BYTES, FRAME_MS
from tools.prepare_voice_model import MODEL, unpack


def test_window_open_autostarts_once_and_stop_wins(monkeypatch):
    created = []
    class Thread:
        def __init__(self, **options): self.running = False; created.append(self)
        def start(self): self.running = True
        def is_alive(self): return self.running
    monkeypatch.setattr('assistant.voice.Thread', Thread)
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='win32')
    voice.available = lambda: (True, 'fixture')
    assert not voice.status()['running']  # Construction/headless readiness never opens a mic.
    assert voice.app_opened()['running']
    assert len(created) == 1
    voice.app_opened()
    assert len(created) == 1
    voice.stop(); created[0].running = False
    assert not voice.app_opened()['running']
    assert len(created) == 1
    voice.start()
    assert len(created) == 2
    voice.stop()


def test_stop_before_window_show_prevents_delayed_autostart(monkeypatch):
    def unexpected(**options): raise AssertionError('microphone worker must not start')
    monkeypatch.setattr('assistant.voice.Thread', unexpected)
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='win32')
    voice.available = lambda: (True, 'fixture')
    voice.stop()
    assert not voice.app_opened()['running']


def test_autostart_optout_unavailable_and_cloud_do_not_listen(monkeypatch):
    def unexpected(**options): raise AssertionError('microphone worker must not start')
    monkeypatch.setattr('assistant.voice.Thread', unexpected)
    off = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='win32', autostart=False)
    off.available = lambda: (True, 'fixture')
    assert not off.app_opened()['running']
    missing = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='win32')
    missing.available = lambda: (False, 'fixture missing model')
    assert not missing.app_opened()['running']
    assert 'fixture missing model' in missing.status()['message']
    assert missing.autostart_attempted
    cloud = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='linux')
    assert not cloud.app_opened()['running']


def test_wake_gate_discards_ambient_and_only_forwards_post_wake_text():
    now = [100.0]
    gate = WakeGate(clock=lambda: now[0])
    assert gate.feed('这是环境里的私人对话') == ('ignore', '')
    assert gate.feed('刚刚那句话不要发送 夏 鱼 洛，今天星期几') == ('chat', '今天星期几')
    assert gate.feed('再介绍一下你自己') == ('chat', '再介绍一下你自己')
    now[0] += 31
    assert gate.feed('这句已超时不会发送') == ('ignore', '')
    assert gate.feed('夏雨洛') == ('wake', '')
    assert gate.feed('结束对话') == ('sleep', '')
    assert gate.feed('睡眠后不发送') == ('ignore', '')
    assert gate.feed('夏鱼洛停止监听') == ('stop', '')
    assert gate.feed('关闭后不发送') == ('ignore', '')


def test_wake_gate_resumes_window_only_after_answer_and_bounds_input():
    now = [10.0]
    gate = WakeGate(clock=lambda: now[0])
    gate.feed('夏鱼洛')
    now[0] += 50
    gate.resume()
    assert gate.feed('请继续') == ('chat', '请继续')
    assert len(gate.feed('x' * 9000)[1]) == 2000


def test_conversation_gate_needs_no_name_or_follow_up_window():
    gate = ConversationGate()
    assert gate.feed('今天星期几') == ('chat', '今天星期几')
    assert gate.feed('  hello   world  ') == ('chat', 'hello world')
    assert gate.feed('夏鱼洛，请介绍一下你自己') == ('chat', '夏鱼洛，请介绍一下你自己')
    assert gate.feed(' \n ，。！？,.!?、 ') == ('ignore', '')
    assert len(gate.feed('x' * 9000)[1]) == 2000


@pytest.mark.parametrize('command', ['停止对话', '结束对话', '退出语音', '停止监听', '夏鱼洛，停止监听！'])
def test_conversation_stop_closes_gate_without_wake_rearm(command):
    gate = ConversationGate()
    assert gate.feed(command) == ('stop', '')
    assert gate.feed('夏鱼洛') == ('ignore', '')
    assert gate.feed('稍后这句也不发送') == ('ignore', '')


@pytest.mark.parametrize('timeout_first', [False, True])
def test_running_voice_uses_no_wake_gate_and_revokes_when_ended(monkeypatch, timeout_first):
    calls, replies = [], []
    phrases = ['今天星期几', '再说一句', '结束对话'] if timeout_first else ['今天星期几', '结束对话']

    class Stream:
        def __init__(self, *, callback, **kwargs):
            self.callback = callback
            self.samplerate = kwargs['samplerate']
        def close(self):
            calls.append('close microphone')
        def stop(self):
            calls.append('pause microphone')
        def start(self):
            if voice.reply_error:
                calls.append(('resumed', voice.reply_error))
            silence = VOICE_ENDPOINT_MS // FRAME_MS
            self.callback(b'\x12' * (FRAME_BYTES * 4) + bytes(FRAME_BYTES * silence), (4 + silence) * 320, None, None)

    class Recognizer:
        def __init__(self, *args):
            self.count = 0
        def AcceptWaveform(self, audio):
            return False
        def PartialResult(self):
            return '{}'
        def FinalResult(self):
            self.count += 1
            return json.dumps({'text': phrases[self.count - 1]})
        def Reset(self):
            pass

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def request(self, method, url, *, json):
            calls.append((method, url, json))
            return httpx.Response(200, json={'session_id': 'a' * 32, 'voice_token': 'fixture-lease'})
        def stream(self, method, url, *, json, timeout):
            assert url.endswith('/api/chat') and json['voice_token'] == 'fixture-lease'
            replies.append(json['message'])
            if timeout_first and len(replies) == 1:
                return nullcontext(httpx.Response(200, text='data: {"type":"error","code":"first_text_timeout"}\n\n'))
            return nullcontext(httpx.Response(200, text='data: {"type":"text","text":"星期五"}\n\n'
                                                       'data: {"type":"done"}\n\n'))

    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(
        __spec__=ModuleSpec('sounddevice', loader=None), RawInputStream=Stream, default=SimpleNamespace(device=(0, -1)),
        query_devices=lambda: [{'name': 'Fixture', 'hostapi': 0, 'default_samplerate': 16000, 'max_input_channels': 1}],
        query_hostapis=lambda: [{'name': 'WASAPI'}], check_input_settings=lambda **_: None, PortAudioError=RuntimeError))
    monkeypatch.setitem(sys.modules, 'vosk', SimpleNamespace(
        __spec__=ModuleSpec('vosk', loader=None), SetLogLevel=lambda _: None,
        Model=lambda _: object(), KaldiRecognizer=Recognizer))
    monkeypatch.setattr('assistant.voice.httpx.Client', Client)
    monkeypatch.setattr('assistant.voice_audio.webrtcvad.Vad',
                        lambda _: SimpleNamespace(is_speech=lambda frame, rate: bool(frame[0])))
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='win32')
    voice._speak = lambda text, **_: calls.append(('speak', text))
    voice._run()
    assert replies == phrases[:-1]
    assert calls.count(('speak', '星期五')) == 1
    if timeout_first:
        assert ('resumed', '等待 Codex 首段正文超时，本轮已停止。') in calls
    assert 0 <= voice.startup_timing['device_open_ms'] <= voice.startup_timing['first_audio_ms']
    assert 0 <= voice.reply_timing['first_text_ms'] <= voice.reply_timing['complete_ms']
    assert voice.stop_event.is_set() and voice.voice_token is None
    assert any(isinstance(call, tuple) and '/voice/revoke' in call[1] for call in calls)
    assert voice.status()['mode'] == 'conversation' and voice.status()['wake_word'] is None


def test_mic_uses_vosk_while_sensevoice_loads_then_reuses_both_models(tmp_path, monkeypatch):
    inputs, models, decoder_loads, decoded = Queue(), [], [], []
    loading, release = Event(), Event()
    sensevoice = tmp_path / 'sensevoice-model'
    sensevoice.mkdir()
    (sensevoice / 'model.int8.onnx').touch()

    class Recognizer:
        def __init__(self, *args): pass
        def Reset(self): pass
        def AcceptWaveform(self, frame): return False
        def PartialResult(self): return '{}'
        def FinalResult(self): return '{"text":"先用本机转写"}'

    def decoder(path):
        decoder_loads.append(path)
        loading.set()
        assert release.wait(4)
        def decode(pcm):
            decoded.append(len(pcm))
            return '精确转写'
        return decode

    def open_input(sd, selected, callback):
        inputs.put(callback)
        return SimpleNamespace(abort=lambda: None, close=lambda: None), {
            'name': 'Fixture', 'sample_rate': 16000, 'channels': 1, 'dtype': 'int16'}

    def wait_until(predicate):
        end = time.monotonic() + 3
        while not predicate() and time.monotonic() < end:
            time.sleep(.01)
        assert predicate(), voice.status()

    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace())
    monkeypatch.setitem(sys.modules, 'vosk', SimpleNamespace(SetLogLevel=lambda _: None,
        Model=lambda path: models.append(path) or object(), KaldiRecognizer=Recognizer))
    monkeypatch.setattr('assistant.voice_audio.open_input', open_input)
    monkeypatch.setattr('assistant.voice_audio.sensevoice_decoder', decoder)
    monkeypatch.setattr('assistant.voice_audio.webrtcvad.Vad',
                        lambda _: SimpleNamespace(is_speech=lambda frame, rate: bool(frame[0])))
    voice = DesktopVoice('http://localhost', 'fixture', platform='win32', model=tmp_path / 'voice-model')
    voice.available = lambda: (True, '')
    silence_frames = VOICE_ENDPOINT_MS // FRAME_MS
    voiced, silence = b'\x22' * (FRAME_BYTES * 6), bytes(FRAME_BYTES * silence_frames)
    try:
        voice.start(diagnostic=True)
        receive = inputs.get(timeout=3)
        assert loading.wait(3)
        receive(voiced, 6 * 320, None, None)
        wait_until(lambda: voice.capture.get('utterance_active'))
        assert voice.engine == 'vosk' and voice.phase == 'listening' and not release.is_set()
        release.set()
        voice._sensevoice_thread.join(3)
        receive(silence, silence_frames * 320, None, None)
        wait_until(lambda: voice.capture.get('last_text') == '先用本机转写')
        assert not decoded
        wait_until(lambda: voice.engine == 'sensevoice')
        receive(voiced + silence, (6 + silence_frames) * 320, None, None)
        wait_until(lambda: voice.capture.get('last_text') == '精确转写')
        assert decoded[0] > len(voiced)
        voice.stop()
        voice.thread.join(3)
        assert not voice.thread.is_alive()
        voice.start(diagnostic=True)
        again = inputs.get(timeout=3)
        again(voiced + silence, (6 + silence_frames) * 320, None, None)
        wait_until(lambda: voice.capture.get('last_text') == '精确转写')
        assert voice.startup_timing['vosk_cached'] is True
        assert len(models) == len(decoder_loads) == 1
    finally:
        release.set()
        voice.stop()
        if voice.thread:
            voice.thread.join(3)


def test_voice_is_opt_in_and_unavailable_on_cloud():
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture', platform='linux')
    assert not voice.status()['running']
    assert not voice.status()['available']
    with pytest.raises(ValueError, match='仅 Windows'):
        voice.start()
    voice.stop()
    assert voice.stop_event.is_set()


def test_voice_reuses_speaker_and_muted_speech_never_stops_microphone():
    calls = []

    class Muted:
        def set_activity_callback(self, callback):
            self.callback = callback

        def say(self, text, *, source):
            calls.append((text, source))
            raise ValueError('回复朗读已关闭。')

        def stop(self, source=None):
            calls.append(('stop', source))

    shared = Muted()
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture', speech=shared)
    voice._speak('只显示文字')
    assert not voice.stop_event.is_set()
    assert voice.status()['reply_audio_error'] and '回复朗读已关闭' in voice.status()['reply_audio']
    assert calls == [('只显示文字', 'voice')]
    voice.stop()
    assert calls[-1] == ('stop', 'voice')


def test_external_chat_playback_pauses_and_flushes_asr_then_resumes():
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture')
    samples = Queue()
    samples.put(b'old buffered audio')
    paused, finished = Event(), Event()
    calls = []
    stream = SimpleNamespace(stop=lambda: (calls.append('stop'), paused.set()), start=lambda: calls.append('start'))
    voice._speech_activity(True)
    worker = Thread(target=lambda: (voice._pause_for_playback(stream, samples, lambda: calls.append('reset')), finished.set()))
    worker.start()
    assert paused.wait(2)
    assert samples.empty()
    samples.put(b'possible speaker tail')
    voice._speech_activity(False)
    assert finished.wait(2)
    worker.join(2)
    assert samples.empty() and calls == ['stop', 'reset', 'reset', 'start']
    assert voice.phase == 'listening' and not voice.stop_event.is_set()


def test_stopping_microphone_during_playback_never_restarts_it():
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture')
    calls = []
    paused = Event()
    stream = SimpleNamespace(stop=lambda: paused.set(), start=lambda: calls.append('unexpected restart'))
    voice._speech_activity(True)
    worker = Thread(target=lambda: voice._pause_for_playback(stream, Queue(), lambda: None))
    worker.start()
    assert paused.wait(2)
    voice.stop()
    worker.join(2)
    voice._speech_activity(False)
    assert not worker.is_alive() and not calls


def test_voice_routes_auth_confirmation_and_no_mobile_access(client_factory):
    client, _ = client_factory()
    app = client.app
    assert client.get('/api/voice', headers={'X-Assistant-Token': ''}).status_code == 403
    assert client.post('/api/voice/start', json={'confirm': False}).status_code == 400
    assert client.post('/api/voice/start', json={'confirm': True}).status_code == 409
    assert client.get('/api/voice').json()['running'] is False
    class Voice:
        running = False
        def status(self): return {'available': True, 'running': self.running}
        def start(self, *, diagnostic=False): self.running = True; return {**self.status(), 'diagnostic': diagnostic}
        def stop(self): self.running = False
    app.state.voice = Voice()
    assert client.post('/api/voice/start', json={'confirm': True, 'diagnostic': True}).json()['diagnostic']
    app.state.updating = True
    assert client.post('/api/voice/start', json={'confirm': True}).status_code == 409
    assert client.post('/api/voice/stop').json()['stopped']
    assert app.state.voice.running is False


def test_voice_chat_reuses_original_chat_and_never_approves_actions():
    calls = []
    def transport(request):
        calls.append(request)
        if request.url.path.endswith('/sessions'):
            return httpx.Response(200, json={'id': 'a' * 32})
        assert request.url.path == '/api/chat'
        assert json.loads(request.content)['mode'] == 'chat'
        packets = [{'type': 'text', 'text': '需要批准'}, {'type': 'action', 'action': {'id': 'fixture'}}, {'type': 'done'}]
        return httpx.Response(200, text=''.join('data: ' + json.dumps(p) + '\n\n' for p in packets))
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture')
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert '批准' in voice._chat(client, '你好')
    assert len(calls) == 2
    assert not any('actions' in request.url.path for request in calls)


def test_voice_chat_rejects_incomplete_stream_without_retry():
    calls = []
    def transport(request):
        calls.append(request)
        return httpx.Response(200, text='data: {"type":"text","text":"partial"}\n\n')
    voice = DesktopVoice('http://127.0.0.1:12345', 'fixture')
    voice.session = 'a' * 32
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(ValueError, match='中断'):
            voice._chat(client, '你好')
    assert len(calls) == 1
    assert voice.connection is None


def test_voice_preserves_the_reason_from_chat_http_errors():
    voice = DesktopVoice('http://localhost', 'fixture')
    voice.session = 'a' * 32
    transport = httpx.MockTransport(lambda _: httpx.Response(409, json={'detail': '未找到官方 Codex CLI。'}))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ValueError, match='未找到官方 Codex CLI'):
            voice._chat(client, '你好')
    assert voice.connection is None


def test_offline_model_extraction_hash_and_preservation(tmp_path):
    archive = tmp_path / 'model.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        bundle.writestr(MODEL + '/am/final.mdl', b'fixture-only-not-a-model')
    with pytest.raises(ValueError, match='checksum'):
        unpack(archive, tmp_path / 'wrong', '0' * 64)
    assert not (tmp_path / 'wrong').exists()
    digest = unpack(archive, tmp_path / 'model')
    assert json.loads((tmp_path / 'model/xiayuluo-model.json').read_text())['sha256'] == digest
    with pytest.raises(ValueError, match='exists'):
        unpack(archive, tmp_path / 'model')


@pytest.mark.parametrize('entry', [MODEL + '/../escape', '/absolute', MODEL + '/x\\bad', MODEL + '/bad:ads', MODEL + '/CON', MODEL + '/trailing.'])
def test_model_archive_rejects_unsafe_paths(tmp_path, entry):
    archive = tmp_path / 'bad.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        bundle.writestr(MODEL + '/am/final.mdl', 'fixture')
        info = zipfile.ZipInfo()
        info.filename = entry  # ZipInfo(name) would normalize backslashes on Windows.
        bundle.writestr(info, 'bad')
    with pytest.raises(ValueError, match='Unsafe'):
        unpack(archive, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()
