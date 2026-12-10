import json
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace

import numpy as np
import pytest

from assistant.voice import DesktopVoice, MIC_LEVELS, VOICE_ENDPOINT_MS
from assistant.voice_audio import FRAME_BYTES, FRAME_MS, InputDevice, MicrophoneError, PcmFrames, VoskPhrase, level_dbfs, open_input


class PortAudioError(Exception):
    pass


def host(check, stream):
    def device(name, inputs):
        return {'name': name, 'max_input_channels': inputs, 'hostapi': 0, 'default_samplerate': 48000}
    return SimpleNamespace(default=SimpleNamespace(device=(0, 1)), PortAudioError=PortAudioError,
                           query_devices=lambda: [device('Built-in mic', 1), device('Speakers', 0), device('USB mic', 2)],
                           query_hostapis=lambda: [{'name': 'WASAPI'}], check_input_settings=check, RawInputStream=stream)


def test_selected_microphone_falls_back_after_format_probe_or_open_failure():
    attempts, closed = [], []

    def check(device, channels, samplerate, dtype):
        assert device == 2 and dtype == 'int16'
        if (channels, samplerate) not in {(1, 48000), (2, 48000)}:
            raise PortAudioError

    def stream(**options):
        attempts.append(options)

        def start():
            if options['channels'] == 1:
                raise PortAudioError
        return SimpleNamespace(start=start, close=lambda: closed.append(options['channels']), samplerate=48000)

    usb = InputDevice(2, 'USB mic', 'WASAPI', 48000, 2)
    sd = host(check, stream)
    _, opened = open_input(sd, usb.id, lambda *_: None)
    assert opened == {**usb.public(), 'sample_rate': 48000, 'channels': 2, 'dtype': 'int16'}
    assert [(a['channels'], a['blocksize']) for a in attempts] == [(1, 960), (2, 960)]
    assert closed == [1]
    with pytest.raises(MicrophoneError, match='所选麦克风不存在'):
        open_input(sd, 'f' * 24, lambda *_: None)


@pytest.mark.parametrize('rate', [44100, 48000])
def test_live_resampler_keeps_stereo_blocks_contiguous_and_reports_measured_level(rate):
    source = PcmFrames(rate, 2)
    t = np.arange(rate) / rate
    tone = (12000 * np.sin(2 * np.pi * 500 * t)).astype('<i2')
    stereo = np.column_stack([tone, tone // 2])
    frames = [frame for block in np.array_split(stereo, 50) for frame in source.feed(block.tobytes())]
    assert 45 <= len(frames) <= 50 and all(len(frame) == FRAME_BYTES for frame in frames)
    assert level_dbfs(frames[10]) == pytest.approx(-14.2, abs=0.5)
    assert level_dbfs(bytes(FRAME_BYTES)) == -90
    source.reset()
    silence = source.feed(bytes(rate * 4))
    assert silence and all(frame == bytes(FRAME_BYTES) for frame in silence)


def test_phrase_keeps_early_onset_shows_partial_and_joins_short_pause():
    quiet, voiced = bytes(FRAME_BYTES), b'\x01' * FRAME_BYTES
    accepted, resets = [], []

    def accept(frame):
        accepted.append(frame)
        return len(accepted) == 10  # A Vosk endpoint well before our turn ends.

    recognizer = SimpleNamespace(Reset=lambda: resets.append(True), AcceptWaveform=accept,
                                 Result=lambda: '{"text":"回 到"}', PartialResult=lambda: '{"partial":"桌"}',
                                 FinalResult=lambda: '{"text":"桌 面"}')
    phrase = VoskPhrase(recognizer, is_speech=lambda frame, _: frame == voiced)
    assert all(phrase.feed(frame) is None for frame in [quiet] * 4 + [voiced] * 8)
    assert accepted[:4] == [quiet] * 4
    assert all(phrase.feed(quiet) is None for _ in range(30))
    assert phrase.partial == '回到桌'
    assert all(phrase.feed(frame) is None for frame in [voiced] * 8 + [quiet] * 49)
    assert phrase.feed(quiet) == '回到桌面'
    assert phrase.partial == '' and len(resets) == 2


def test_headset_profile_filters_quiet_speech_and_waits_for_a_natural_pause():
    far = np.full(FRAME_BYTES // 2, 52, dtype='<i2').tobytes()
    near = np.full(FRAME_BYTES // 2, 6200, dtype='<i2').tobytes()
    recognizer = SimpleNamespace(Reset=lambda: None, AcceptWaveform=lambda _: False,
                                 PartialResult=lambda: '{}', FinalResult=lambda: '{"text":"已经说完"}')
    phrase = VoskPhrase(recognizer, is_speech=lambda *_: True, min_level=MIC_LEVELS['headset'],
                        endpoint_ms=VOICE_ENDPOINT_MS)
    assert all(phrase.feed(far) is None for _ in range(150))
    assert phrase.duration == 0
    # A 1.4-second pause between clauses used to submit the first clause.
    assert all(phrase.feed(frame) is None for frame in [near] * 10 + [far] * 70 + [near] * 10)
    assert all(phrase.feed(far) is None for _ in range(VOICE_ENDPOINT_MS // FRAME_MS - 1))
    assert phrase.feed(far) == '已经说完'


@pytest.mark.parametrize(('precise', 'expected', 'engine'), [
    ('打开 E 盘', '打开 E 盘', 'sensevoice'), ('', '打 开 一 盘'.replace(' ', ''), 'vosk'),
])
def test_final_decoder_receives_the_entire_bounded_utterance(precise, expected, engine):
    quiet, voiced = bytes(FRAME_BYTES), b'\x01' * FRAME_BYTES
    decoded = []

    def finalize(pcm):
        decoded.append(bytes(pcm))
        return precise

    recognizer = SimpleNamespace(Reset=lambda: None, AcceptWaveform=lambda _: False,
                                 PartialResult=lambda: '{"partial":"打 开"}',
                                 FinalResult=lambda: '{"text":"打 开 一 盘"}')
    phrase = VoskPhrase(recognizer, is_speech=lambda frame, _: frame == voiced, final_decoder=finalize)
    utterance = [quiet] * 3 + [voiced] * 6 + [quiet] * 12 + [voiced] * 6 + [quiet] * 50
    assert all(phrase.feed(frame) is None for frame in utterance[:-1])
    assert phrase.partial == '打开'
    assert phrase.feed(utterance[-1]) == expected
    assert decoded == [b''.join(utterance)] and phrase.last_engine == engine and phrase.duration == 0


def test_float_only_device_is_opened_and_converted_to_vosk_pcm():
    def check(dtype, **_):
        if dtype != 'float32':
            raise PortAudioError

    sd = host(check, lambda **options: SimpleNamespace(start=lambda: None, samplerate=options['samplerate']))
    _, device = open_input(sd, None, lambda *_: None)
    assert device['dtype'] == 'float32' and device['name'] == 'Built-in mic'
    converter = PcmFrames(device['sample_rate'], device['channels'], device['dtype'])
    frame, = converter.feed(np.full(320, .5, dtype='<f4').tobytes())
    assert level_dbfs(frame) == pytest.approx(-6, abs=.1)


def test_microphone_selection_is_persistent_and_busy_selection_is_rejected(tmp_path, monkeypatch):
    path = tmp_path / 'voice-input.json'
    microphone = 'a' * 24
    path.write_text(json.dumps({'device': microphone}), encoding='utf-8')
    voice = DesktopVoice('http://localhost', 'fixture', data_dir=tmp_path)
    assert voice.input_id == microphone and voice.sensitivity == 'headset'
    assert voice.status()['endpoint_ms'] == 1800
    monkeypatch.setattr(voice, 'inputs', lambda: {'devices': [{'id': microphone, 'selectable': True}]})
    assert voice.select_input(microphone, sensitivity='strict', endpoint_ms=3000) == {'selected': microphone}
    expected = {'device': microphone, 'sensitivity': 'strict', 'endpoint_ms': 3000}
    assert json.loads(path.read_text()) == expected
    reopened = DesktopVoice('http://localhost', 'fixture', data_dir=tmp_path)
    assert reopened.input_id == microphone
    assert reopened.status()['min_level_dbfs'] == MIC_LEVELS['strict']
    assert reopened.status()['endpoint_ms'] == 3000
    with pytest.raises(ValueError, match='等待时间'):
        voice.select_input(microphone, endpoint_ms=0)
    voice.thread = SimpleNamespace(is_alive=lambda: True)
    with pytest.raises(ValueError, match='先停止监听'):
        voice.select_input(None)
    assert json.loads(path.read_text()) == expected


def test_local_diagnosis_keeps_transcript_and_meter_without_dispatch(monkeypatch):
    voice = DesktopVoice('http://localhost', 'fixture')
    monkeypatch.setattr(voice, '_chat', lambda *args: pytest.fail('diagnostics must not dispatch'))
    samples, overflow = Queue(), Event()
    samples.put((np.full(320, 16384, dtype='<i2')).tobytes())
    decoded = Event()

    class Phrase:
        @property
        def partial(self):
            decoded.set()
            voice.stop_event.set()
            return '回到桌'

        def feed(self, _, *, dbfs=None):
            return '回到桌面'

    runner = Thread(target=voice._listen, args=(samples, overflow, None,
                    {'name': 'Test mic', 'sample_rate': 16000, 'channels': 1, 'dtype': 'int16'}, Phrase(), None))
    runner.start()
    assert decoded.wait(2)
    runner.join(2)
    assert not runner.is_alive()
    assert voice.capture['level_dbfs'] == pytest.approx(-6, abs=.1)
    assert voice.capture['frames'] == 1 and voice.capture['partial'] == '回到桌'
    assert voice.capture['last_text'] == '回到桌面'
