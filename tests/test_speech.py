from pathlib import Path
from queue import Queue
from threading import Event, Thread, get_ident
import json
import sys
import time
from types import SimpleNamespace

import numpy as np
import pytest

from assistant.azure_speech import AZURE_VOICE_ID
from assistant.character_voice import CHARACTER_VOICE_ID, CharacterVoice, open_output, output_devices
from assistant.speech import NativeSpeech, _SystemDriver, speech_text


class Driver:
    def __init__(self, *, blocking=False, chinese=True, failing=False):
        self.blocking, self.chinese, self.failing = blocking, chinese, failing
        self.started = Queue()
        self.calls = []
        self.release = Event()

    def record(self, name, *args):
        self.calls.append((name, get_ident(), args))

    def voices(self):
        self.record('voices')
        return [{'id': 'local-zh', 'name': '本机中文声音', 'chinese': self.chinese},
                {'id': 'local-other', 'name': '其他本机声音', 'chinese': False}]

    def select(self, voice_id):
        self.record('select', voice_id)

    def speak(self, text, cancelled):
        self.record('speak', text)
        self.started.put(text)
        if self.failing:
            raise RuntimeError('fake sensitive driver error must not surface')
        while self.blocking and not self.release.wait(.005):
            if cancelled():
                break

    def close(self):
        self.record('close')


def speech(tmp_path, **driver_options):
    driver = Driver(**driver_options)
    speaker = NativeSpeech(tmp_path, driver_factory=lambda: driver)
    assert speaker.ready.wait(3)
    return speaker, driver


def test_plain_speech_removes_code_markdown_links_and_bounds_length():
    value, truncated = speech_text('## 你好\n\n- **世界**\n[文档](https://example.com/a)\n```python\nprint("密钥")\n```\nhttps://secret.invalid/token\n<img src="private">')
    assert '你好' in value and '世界' in value and '文档' in value
    assert 'print' not in value and '密钥' not in value and 'https' not in value and 'private' not in value
    assert not any(mark in value for mark in ('#', '*', '<', '>'))
    assert not truncated
    value, truncated = speech_text('长' * 3001)
    assert truncated and value.endswith('剩余内容请查看文字。')


def test_native_speech_is_independent_of_microphone_and_all_driver_calls_share_one_thread(tmp_path):
    speaker, driver = speech(tmp_path)
    try:
        assert speaker.status()['enabled'] and speaker.status()['available']
        assert speaker.status()['engine'] == 'system'
        ticket = speaker.say('你好，世界。', expected_generation=0)
        assert ticket.done.wait(3)
        assert not ticket.cancelled and not ticket.error
        assert driver.started.get(timeout=1) == '你好，世界。'
    finally:
        speaker.close()
    assert not speaker.thread.is_alive()
    assert len({call[1] for call in driver.calls}) == 1
    assert driver.calls[0][1] != get_ident()
    assert driver.calls[-1][0] == 'close'
    assert not any(name in vars(speaker) for name in ('model', 'microphone', 'voice_token'))


def test_latest_reply_wins_and_stop_never_replays_cancelled_queue(tmp_path):
    speaker, driver = speech(tmp_path, blocking=True)
    try:
        first = speaker.say('第一条')
        assert driver.started.get(timeout=1) == '第一条'
        second = speaker.say('旧排队')
        newest = speaker.say('最新回复')
        assert second.done.wait(1) and second.cancelled
        assert driver.started.get(timeout=3) == '最新回复'
        speaker.stop()
        assert first.done.wait(3) and newest.done.wait(3)
        assert first.cancelled and newest.cancelled
        assert driver.started.empty()
        assert speaker.status()['generation'] == 1
    finally:
        speaker.close()


def test_stop_and_mute_reject_delayed_reply_generation_and_preserve_preference(tmp_path):
    speaker, driver = speech(tmp_path)
    try:
        old = speaker.status()['generation']
        speaker.stop()
        with pytest.raises(ValueError, match='旧回复'):
            speaker.say('延迟回复', expected_generation=old)
        speaker.configure(False)
        with pytest.raises(ValueError, match='关闭'):
            speaker.say('不要朗读')
        speaker.configure(True, 'local-other')
        assert speaker.status()['voice_id'] == 'local-other'
        assert json.loads((tmp_path / 'speech.json').read_text(encoding='utf-8')) == {
            'schema': 1, 'enabled': True, 'voice_id': 'local-other'}
        for generation in (True, -1, old):
            with pytest.raises(ValueError, match='旧回复'):
                speaker.say('旧回复', expected_generation=generation)
        ticket = speaker.say('A new reply.', expected_generation=speaker.status()['generation'])
        assert ticket.done.wait(3)
        assert ('local-other',) in [args for name, _, args in driver.calls if name == 'select']
    finally:
        speaker.close()
    restored, _ = speech(tmp_path)
    try:
        assert restored.status()['enabled'] and restored.status()['voice_id'] == 'local-other'
    finally:
        restored.close()


def test_microphone_stop_only_cancels_voice_not_chat_reply(tmp_path):
    speaker, driver = speech(tmp_path, blocking=True)
    try:
        chat = speaker.say('普通文字回复', source='chat')
        driver.started.get(timeout=1)
        before = speaker.status()['generation']
        speaker.stop(source='voice')
        assert not chat.cancelled and speaker.status()['generation'] == before
        speaker.stop()
        assert chat.done.wait(3) and chat.cancelled
    finally:
        speaker.close()


def test_live_microphone_cancels_background_speech_and_keeps_explicit_reply(tmp_path):
    speaker, driver = speech(tmp_path, blocking=True)
    try:
        background = speaker.say('之前的主动提示', source='proactive')
        assert driver.started.get(timeout=1) == '之前的主动提示'
        speaker.block_background(True)
        assert background.done.wait(2) and background.cancelled
        for source in ('proactive', 'autonomy', 'greeting'):
            with pytest.raises(ValueError, match='仅显示文字'):
                speaker.say('延迟来的主动提示', source=source)
        reply = speaker.say('明确发出的语音回复', source='voice')
        assert driver.started.get(timeout=1) == '明确发出的语音回复'
        assert not reply.cancelled
    finally:
        speaker.close()


def test_missing_or_failed_system_voice_reports_reason_without_affecting_text(tmp_path):
    speaker, _ = speech(tmp_path, chinese=False)
    try:
        assert not speaker.status()['available'] and '中文声音' in speaker.status()['reason']
        with pytest.raises(ValueError, match='中文声音'):
            speaker.say('不会说出')
    finally:
        speaker.close()
    failed, _ = speech(tmp_path, failing=True)
    try:
        ticket = failed.say('设备失败')
        assert ticket.done.wait(3)
        assert '系统朗读失败' in ticket.error
        assert 'sensitive' not in str(failed.status())
    finally:
        failed.close()


def test_bundled_character_voice_works_without_system_chinese_audio(tmp_path, monkeypatch):
    asset = tmp_path / 'model.onnx'
    asset.touch()
    class CharacterFixture(Driver):
        def speak(self, text, cancelled, *, output_id, begin_output):
            if begin_output():
                return super().speak(text, cancelled)

    driver = CharacterFixture()
    driver.preferences = lambda *_: None

    def no_system():
        raise RuntimeError('no system sound')

    monkeypatch.setattr('assistant.speech.CHARACTER_VOICE_DIR', tmp_path)
    monkeypatch.setattr('assistant.speech.CharacterVoice', lambda: driver)
    monkeypatch.setattr('assistant.speech._SystemDriver', no_system)
    speaker = NativeSpeech(tmp_path, platform='win32')
    try:
        assert speaker.ready.wait(3)
        assert speaker.status()['engine'] == 'character'
        assert speaker.voices()[0]['id'] == CHARACTER_VOICE_ID
        assert speaker.voices()[0]['source'] == 'bundled-character'
        ticket = speaker.say('你好，我是夏鱼洛。', source='voice')
        assert driver.started.get(timeout=1) == '你好，我是夏鱼洛。'
        assert ticket.done.wait(2) and not ticket.error
    finally:
        speaker.close()


def windows_audio(**hooks):
    devices = [
        {'name': '系统映射器', 'hostapi': 0, 'default_samplerate': 44100, 'max_output_channels': 2},
        {'name': '测试耳机', 'hostapi': 1, 'default_samplerate': 48000, 'max_output_channels': 2},
    ]
    return SimpleNamespace(query_devices=lambda: devices,
        query_hostapis=lambda: [{'name': 'MME', 'default_output_device': 0}, {'name': 'Windows WASAPI', 'default_output_device': 1}],
        default=SimpleNamespace(device=(-1, 0)), PortAudioError=RuntimeError, **hooks)


def test_character_playback_uses_device_format_and_aborts_on_stop(monkeypatch):
    sent, calls = [], []

    def check_output(**options):
        assert options['device'] == 1
        if (options['samplerate'], options['channels'], options['dtype']) != (48000, 2, 'int16'):
            raise RuntimeError('unsupported device rate')

    stream = SimpleNamespace(start=lambda: calls.append('start'), abort=lambda: calls.append('abort'),
                             stop=lambda: calls.append('stop'), close=lambda: calls.append('close'),
                             write=sent.append)
    monkeypatch.setitem(sys.modules, 'sounddevice', windows_audio(check_output_settings=check_output,
                                                                 RawOutputStream=lambda **_: stream))
    voice = CharacterVoice.__new__(CharacterVoice)
    voice.sample_rate = 44100
    voice.render = lambda _: np.full(44100, .2, dtype=np.float32)
    voice.speak('你好。正在准备回答。', lambda: bool(sent))
    assert calls == ['start', 'abort', 'close']
    frames = np.frombuffer(sent[0], dtype='<i2').reshape(-1, 2)
    assert frames.shape == (1200, 2) and np.max(np.abs(frames)) > 819
    assert np.array_equal(frames[:, 0], frames[:, 1])
    sent.clear()
    calls.clear()
    output = voice.speak('你好。', lambda: False)
    assert calls == ['start', 'stop', 'close']
    assert output == {'device': '测试耳机', 'sample_rate': 48000, 'channels': 2, 'frames': 48000}


def test_saved_english_voice_only_plays_english_and_chinese_uses_local_voice(tmp_path):
    path = tmp_path / 'speech.json'
    path.write_text('{"schema":1,"enabled":true,"voice_id":"local-other"}', encoding='ascii')
    original = path.read_bytes()
    speaker, driver = speech(tmp_path)
    try:
        assert speaker.status()['chinese_fallback'] == '本机中文声音'
        for text, source in [('你好，我是夏鱼洛。', 'greeting'), ('你好，今天继续聊。', 'companion'),
                             ('Hello, how are you?', 'chat')]:
            ticket = speaker.say(text, source=source)
            assert ticket.done.wait(3) and not ticket.error
        assert [args[0] for call, _, args in driver.calls if call == 'select'] == [
            'local-zh', 'local-zh', 'local-other']
        assert speaker.status()['voice_id'] == 'local-other' and path.read_bytes() == original
    finally:
        speaker.close()


def test_output_test_sends_pcm_to_the_chosen_device_even_without_azure(tmp_path, monkeypatch):
    frames, used = [], []
    stream = SimpleNamespace(start=lambda: None, stop=lambda: None, close=lambda: None, write=frames.append)
    sd = windows_audio(check_output_settings=lambda **_: None,
                       RawOutputStream=lambda **options: used.append(options['device']) or stream)
    monkeypatch.setitem(sys.modules, 'sounddevice', sd)
    (tmp_path / 'speech.json').write_text(json.dumps({'schema': 1, 'enabled': False, 'voice_id': AZURE_VOICE_ID}))
    driver = Driver()
    speaker = NativeSpeech(tmp_path, platform='win32', driver_factory=lambda: driver)
    try:
        assert speaker.ready.wait(3)
        selected = output_devices(sd)[0]['id']
        state = speaker.configure_output(selected)
        ticket = speaker.say('播放设备测试', source='output-test', expected_generation=state['generation'])
        assert ticket.done.wait(3) and not ticket.error and not ticket.cancelled
        status = speaker.status()
        assert not status['enabled'] and status['voice_id'] == AZURE_VOICE_ID
        assert status['output'] == {'kind': 'tone', 'device': '系统映射器', 'sample_rate': 44100,
                                    'channels': 2, 'frames': 17640}
        assert used == [0] and np.max(np.abs(np.frombuffer(b''.join(frames), dtype='<f4'))) > .16
        assert driver.started.empty() and not status['output_error']
    finally:
        speaker.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows SAPI is required')
def test_windows_sapi_synthesizes_audible_pcm_without_default_audio_endpoint(monkeypatch):
    sent, used = [], []
    stream = SimpleNamespace(start=lambda: None, stop=lambda: None, close=lambda: None, write=sent.append)
    sd = windows_audio(check_output_settings=lambda **_: None,
                       RawOutputStream=lambda **options: used.append(options['device']) or stream)
    monkeypatch.setitem(sys.modules, 'sounddevice', sd)
    driver = _SystemDriver()
    try:
        voices = driver.voices()
        english = [voice for voice in voices if any(tag.startswith('en') for tag in voice['languages'])]
        if not english:
            pytest.skip('No English SAPI voice is installed on this machine')
        voice = next((voice for voice in english if 'Zira' in voice['name']), english[0])
        driver.select(voice['id'])
        driver.preferences(180, .6)
        result = driver.speak('Hello. Windows speech playback test.', lambda: False,
                              output_id=output_devices(sd)[0]['id'])
        wave = np.frombuffer(b''.join(sent), dtype='<f4')
        assert used == [0] and result['device'] == '系统映射器'
        assert result['frames'] == wave.size // 2 > 10000 and float(np.max(np.abs(wave))) > .01
    finally:
        driver.close()


def test_explicit_audio_endpoint_is_saved_and_missing_device_does_not_fall_back(tmp_path, monkeypatch):
    stream = SimpleNamespace(start=lambda: None, stop=lambda: None, close=lambda: None)
    opened = []
    sd = windows_audio(check_output_settings=lambda **_: None,
                       RawOutputStream=lambda **options: opened.append(options['device']) or stream)
    monkeypatch.setitem(sys.modules, 'sounddevice', sd)
    speaker = NativeSpeech(tmp_path, platform='win32', driver_factory=Driver)
    try:
        assert speaker.ready.wait(3)
        selected = speaker.outputs()['items'][0]['id']
        assert speaker.outputs()['items'][1]['default']
        assert speaker.configure_output(selected)['output_id'] == selected
        with pytest.raises(ValueError, match='不可用'):
            speaker.configure_output('c' * 24)
        output = open_output(sd, 24000, selected)
        assert output.device == '系统映射器' and opened == [0]
        output.close(False)
        sd.query_devices = lambda: []
        with pytest.raises(ValueError, match='不可用'):
            open_output(sd, 24000, selected)
        assert opened == [0]
    finally:
        speaker.close()
    resumed = NativeSpeech(tmp_path, platform='win32', driver_factory=Driver)
    try:
        assert resumed.ready.wait(3)
        assert resumed.outputs()['selected'] == selected
    finally:
        resumed.close()


def test_companion_can_speak_at_idle_and_yields_if_speech_begins_during_synthesis(tmp_path):
    started, proceed = Event(), Event()
    can_play = True

    class Deferred(Driver):
        def speak_output(self, text, cancelled, output_id, begin_output):
            started.set()
            assert proceed.wait(3)
            if begin_output():
                self.speak(text, cancelled)

    driver = Deferred()
    speaker = NativeSpeech(tmp_path, driver_factory=lambda: driver)
    activity = []
    speaker.set_activity_callback(activity.append)
    try:
        assert speaker.ready.wait(3)
        speaker.block_background(True)
        first = speaker.say('正在合成的陪伴。', source='companion', play_when=lambda: can_play)
        assert started.wait(3) and activity == []
        can_play = False
        proceed.set()
        assert first.done.wait(3) and first.cancelled and activity == [] and driver.started.empty()
        can_play = True
        second = speaker.say('空闲时的陪伴。', source='companion', play_when=lambda: can_play)
        assert second.done.wait(3) and not second.cancelled
        assert driver.started.get(timeout=1) == '空闲时的陪伴。' and activity == [True, False]
    finally:
        proceed.set()
        speaker.close()


def test_muted_volume_has_an_explanation_and_preview_does_not_enable_auto_speech(tmp_path):
    driver = Driver()
    driver.preferences = lambda *_: None
    speaker = NativeSpeech(tmp_path, driver_factory=lambda: driver)
    try:
        assert speaker.ready.wait(3)
        muted = speaker.configure(True, volume=0)
        assert '音量为 0%' in muted['output_error']
        with pytest.raises(ValueError, match='音量为 0%'):
            speaker.say('这里没有发声')
        with pytest.raises(ValueError, match='音量为 0%'):
            speaker.say('播放设备测试', source='output-test')
        assert driver.started.empty()
        off = speaker.configure(False, volume=.7)
        ticket = speaker.say('手动试听。', source='preview', expected_generation=off['generation'])
        assert driver.started.get(timeout=1) == '手动试听。'
        assert ticket.done.wait(2) and not ticket.error
        assert not speaker.status()['enabled']
    finally:
        speaker.close()


def test_stopping_companion_does_not_revoke_a_foreground_reply(tmp_path):
    speaker, driver = speech(tmp_path, blocking=True)
    try:
        companion = speaker.say('随口一说。', source='companion')
        assert driver.started.get(timeout=1) == '随口一说。'
        generation = speaker.status()['generation']
        speaker.stop('companion')
        assert companion.cancelled and speaker.status()['generation'] == generation
        reply = speaker.say('回答你刚刚的问题。', source='voice', expected_generation=generation)
        assert driver.started.get(timeout=2) == '回答你刚刚的问题。'
        speaker.stop()
        assert reply.done.wait(2) and reply.cancelled
    finally:
        speaker.close()


def test_corrupt_config_fails_closed_and_unknown_voice_does_not_overwrite(tmp_path):
    (tmp_path / 'speech.json').write_text('{"enabled":"true"}', encoding='utf-8')
    speaker, _ = speech(tmp_path)
    try:
        assert not speaker.status()['enabled'] and '配置损坏' in speaker.status()['message']
        original = (tmp_path / 'speech.json').read_text()
        with pytest.raises(ValueError, match='未找到'):
            speaker.configure(True, 'https://not-a-system-voice')
        assert (tmp_path / 'speech.json').read_text() == original
        with pytest.raises(ValueError, match='布尔'):
            speaker.configure('yes')
        speaker.configure(False)
        assert '损坏' not in speaker.status()['message']
    finally:
        speaker.close()


def test_configuration_failure_preserves_current_state(tmp_path, monkeypatch):
    speaker, _ = speech(tmp_path)
    try:
        before = speaker.status()

        def fail(*args):
            raise PermissionError('fixture write failure')

        monkeypatch.setattr(speaker, '_save', fail)
        with pytest.raises(ValueError, match='原设置保持'):
            speaker.configure(False)
        assert speaker.status()['enabled'] == before['enabled']
        assert speaker.status()['generation'] == before['generation']
    finally:
        speaker.close()


def test_cloud_constructor_never_initializes_system_audio(tmp_path):
    speaker = NativeSpeech(tmp_path, platform='linux')
    assert speaker.thread is None
    assert not speaker.status()['available']
    assert '云端' in speaker.status()['reason']
    speaker.close()


def test_activity_gate_is_set_before_playback_and_cleared_after_cancel(tmp_path):
    speaker, driver = speech(tmp_path, blocking=True)
    activity = []
    speaker.set_activity_callback(lambda active: activity.append(active))
    try:
        ticket = speaker.say('夏鱼洛不会听到自己的声音')
        driver.started.get(timeout=1)
        assert activity == [True]
        speaker.stop()
        assert ticket.done.wait(3)
        assert activity == [True, False]
    finally:
        speaker.close()


def test_close_cancels_active_and_pending_without_late_playback(tmp_path):
    speaker, driver = speech(tmp_path, blocking=True)
    first = speaker.say('正在说')
    driver.started.get(timeout=1)
    second = speaker.say('不应播报')
    speaker.close()
    assert first.done.is_set() and first.cancelled
    assert second.done.is_set() and second.cancelled
    assert driver.started.empty()
    with pytest.raises(ValueError, match='关闭'):
        speaker.say('已经退出')


def test_empty_and_oversized_speech_cannot_enter_queue(tmp_path):
    speaker, _ = speech(tmp_path)
    try:
        for text in (' ', 'https://example.com/token', 'x' * 100001):
            with pytest.raises(ValueError):
                speaker.say(text)
        ticket = speaker.say('长' * 3500)
        assert ticket.truncated and speaker.status()['truncated']
        assert ticket.done.wait(3)
    finally:
        speaker.close()
