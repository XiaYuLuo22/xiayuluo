"""Microphone format negotiation and local, frame-based speech recognition."""
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
import json
import math
import re

import numpy as np
import soxr
import webrtcvad


ASR_RATE = 16000
FRAME_MS = 20
FRAME_BYTES = ASR_RATE * FRAME_MS // 1000 * 2
SILENCE_DBFS = -90.0


class MicrophoneError(ValueError):
    pass


@dataclass(frozen=True)
class InputDevice:
    index: int
    name: str
    host: str
    rate: int
    channels: int

    @property
    def id(self):
        return sha256(f'{self.host}\0{self.name}'.encode('utf-8')).hexdigest()[:24]

    def public(self):
        return {'id': self.id, 'name': self.name, 'host': self.host}


def input_devices(sd):
    try:
        hosts = sd.query_hostapis()
        devices = [InputDevice(index, info['name'], hosts[info['hostapi']]['name'],
                               round(info['default_samplerate']), info['max_input_channels'])
                   for index, info in enumerate(sd.query_devices()) if info['max_input_channels'] > 0]
        default = sd.default.device[0]
    except (sd.PortAudioError, ValueError, IndexError) as error:
        raise MicrophoneError('无法读取 Windows 麦克风列表，请检查系统输入设备和麦克风权限。') from error
    return devices, default


def open_input(sd, selected, callback):
    devices, default = input_devices(sd)
    matches = [device for device in devices if (device.id == selected if selected else device.index == default)]
    if len(matches) != 1:
        raise MicrophoneError('所选麦克风不存在或名称重复，请重新选择输入设备。' if selected else
                              '没有可用的默认麦克风，请在 Windows 设置默认输入或在 App 中选择。')
    device = matches[0]
    rates = dict.fromkeys(rate for rate in (ASR_RATE, device.rate, 48000, 44100, 32000, 8000) if rate > 0)
    channels_to_try = dict.fromkeys(count for count in (1, 2, device.channels) if count <= min(device.channels, 8))
    supported = False
    for dtype, channels, rate in product(('int16', 'float32'), channels_to_try, rates):
        options = dict(device=device.index, channels=channels, samplerate=rate, dtype=dtype)
        try:
            sd.check_input_settings(**options)
        except sd.PortAudioError:
            continue
        supported = True
        try:
            stream = sd.RawInputStream(**options, blocksize=round(rate * FRAME_MS / 1000), callback=callback)
            try:
                stream.start()
            except BaseException:
                stream.close()
                raise
        except sd.PortAudioError:
            continue
        return stream, {**device.public(), 'sample_rate': round(stream.samplerate), 'channels': channels, 'dtype': dtype}
    if supported:
        raise MicrophoneError(f'无法打开麦克风「{device.name}」，请检查系统权限、占用或重新连接。')
    raise MicrophoneError(f'麦克风「{device.name}」不支持可用的输入格式，请选择其他输入设备。')


class PcmFrames:
    """Downmix and resample continuously, keeping the filter state across callbacks."""
    def __init__(self, rate, channels, dtype='int16'):
        self.rate, self.channels, self.dtype = rate, channels, dtype
        self.reset()

    def reset(self):
        self.buffer = bytearray()
        self.resampler = (soxr.ResampleStream(self.rate, ASR_RATE, 1, dtype='float32', quality='LQ')
                          if self.rate != ASR_RATE else None)

    def feed(self, audio):
        if self.dtype != 'int16' or self.channels != 1 or self.resampler is not None:
            samples = np.frombuffer(audio, dtype='<f4' if self.dtype == 'float32' else '<i2')
            if self.dtype == 'float32':
                samples = np.nan_to_num(np.clip(samples, -1, 32767 / 32768))
                samples = (samples * 32768).astype(np.int16)
            if self.channels != 1:
                samples = samples.reshape(-1, self.channels).mean(axis=1).astype(np.int16)
            if self.resampler is not None:
                # Keep silence silent. SoXR's int16 conversion adds dither.
                filtered = self.resampler.resample_chunk(samples.astype(np.float32))
                samples = np.clip(np.rint(filtered), -32768, 32767).astype(np.int16)
            audio = samples.astype('<i2', copy=False).tobytes()
        self.buffer.extend(audio)
        count = len(self.buffer) // FRAME_BYTES
        frames = [bytes(self.buffer[offset:offset + FRAME_BYTES])
                  for offset in range(0, count * FRAME_BYTES, FRAME_BYTES)]
        del self.buffer[:count * FRAME_BYTES]
        return frames


def level_dbfs(frame):
    samples = np.frombuffer(frame, dtype='<i2').astype(np.float64)
    power = float(np.mean(samples ** 2)) / (32768 ** 2)
    return max(SILENCE_DBFS, round(10 * math.log10(power), 1)) if power else SILENCE_DBFS


def clean_transcript(text):
    text = ' '.join(text.split())
    return re.sub(r'(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])', '', text)[:2000]


class VoskPhrase:
    """Join recognizer segments until the end of a microphone turn."""
    def __init__(self, recognizer, is_speech=None, *, final_decoder=None, min_level=None, endpoint_ms=1000):
        self.recognizer = recognizer
        self.is_speech = is_speech or webrtcvad.Vad(1).is_speech
        self.final_decoder = final_decoder
        self.min_level = min_level
        self.end_frames = endpoint_ms // FRAME_MS
        self.last_engine = 'vosk'
        self.reset()

    def reset(self):
        self.recognizer.Reset()
        self.pre_roll = deque(maxlen=10)
        self.parts = []
        self.pcm = bytearray()
        self.voiced = self.silence = self.duration = 0
        self.partial = ''

    def _accept(self, frame):
        if self.final_decoder is not None:
            self.pcm.extend(frame)
        if self.recognizer.AcceptWaveform(frame):
            self.parts.append(json.loads(self.recognizer.Result()).get('text', ''))

    def feed(self, frame, *, dbfs=None):
        speech = self.is_speech(frame, ASR_RATE)
        if self.min_level is not None:
            dbfs = level_dbfs(frame) if dbfs is None else dbfs
            # Once speaking, retain softer syllables without letting quiet background speech hold the turn open.
            threshold = self.min_level - (8 if self.duration else 0)
            speech = speech and dbfs >= threshold
        if not self.duration:
            self.pre_roll.append(frame)
            self.voiced = self.voiced + 1 if speech else 0
            if self.voiced < 3:
                return None
            self.duration = len(self.pre_roll)
            for previous in self.pre_roll:
                self._accept(previous)
        else:
            self.duration += 1
            self._accept(frame)
        self.silence = 0 if speech else self.silence + 1
        if self.silence >= self.end_frames or self.duration >= 30000 // FRAME_MS:
            self.parts.append(json.loads(self.recognizer.FinalResult()).get('text', ''))
            result = clean_transcript(' '.join(self.parts))
            self.last_engine = 'vosk'
            if self.final_decoder is not None:
                try:
                    precise = clean_transcript(self.final_decoder(self.pcm))
                except (RuntimeError, ValueError):
                    precise = ''
                if precise:
                    result, self.last_engine = precise, 'sensevoice'
            self.reset()
            return result
        if self.duration % 5 == 0:
            partial = json.loads(self.recognizer.PartialResult()).get('partial', '')
            self.partial = clean_transcript(' '.join([*self.parts, partial]))
        return None


def decode_sensevoice(recognizer, pcm):
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768
    stream = recognizer.create_stream()
    stream.accept_waveform(ASR_RATE, samples)
    recognizer.decode_stream(stream)
    return stream.result.text or ''


def sensevoice_decoder(directory):
    from sherpa_onnx import OfflineRecognizer
    recognizer = OfflineRecognizer.from_sense_voice(
        model=str(directory / 'model.int8.onnx'), tokens=str(directory / 'tokens.txt'),
        language='zh', use_itn=False, num_threads=2)

    def decode(pcm):
        return decode_sensevoice(recognizer, pcm)

    return decode
