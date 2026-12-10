"""Bundled offline Mandarin voice, with cancellable Windows audio playback."""
from pathlib import Path
from hashlib import sha256
import re


CHARACTER_VOICE_ID = 'xiayuluo-local-melo'
CHARACTER_VOICE_DIR = Path(__file__).resolve().with_name('character-voice-model')
CHARACTER_VOICE_NAME = '夏鱼洛 · 清亮普通话'


class PlaybackError(ValueError):
    """An audio output error safe to show in the app."""


class CharacterVoice:
    def __init__(self, directory=CHARACTER_VOICE_DIR):
        import sherpa_onnx

        self.generation_config = sherpa_onnx.GenerationConfig
        config = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(directory / 'model.onnx'), lexicon=str(directory / 'lexicon.txt'),
                    tokens=str(directory / 'tokens.txt')),
                num_threads=2, provider='cpu'),
            rule_fsts=','.join(str(directory / rule) for rule in ('phone.fst', 'date.fst', 'number.fst')),
            max_num_sentences=1)
        if not config.validate():
            raise ValueError('随包的夏鱼洛音色资源不完整。')
        self.model = sherpa_onnx.OfflineTts(config)
        self.sample_rate = self.model.sample_rate
        self.speed, self.volume = 1.04, 1.0

    def preferences(self, rate, volume):
        self.speed, self.volume = 1.04 * rate / 180, volume

    def render(self, text):
        import numpy as np

        config = self.generation_config()
        config.sid, config.speed, config.silence_scale = 0, self.speed, .36
        output = self.model.generate(text, config)
        samples = np.asarray(output.samples, dtype=np.float32)
        if samples.size == 0:
            return samples
        if output.sample_rate != self.sample_rate or not np.isfinite(samples).all():
            raise ValueError('离线声音生成的数据无效。')
        peak = float(np.max(np.abs(samples)))
        gain = min(2.4, .94 / max(peak, .001))
        return samples * (gain * self.volume)

    def speak(self, text, cancelled, *, output_id=None, begin_output=lambda: True):
        sentences = re.findall(r'[^。！？!?；;]{1,48}[。！？!?；;]*', text)
        return play_pcm((self.render(sentence) for sentence in sentences if sentence.strip()), self.sample_rate,
                        cancelled, output_id=output_id, begin_output=begin_output)


def play_pcm(segments, sample_rate, cancelled, *, output_id=None, begin_output=lambda: True):
    import sounddevice as sd
    import soxr

    output = None
    completed = False
    try:
        segments = iter(segments)
        while not cancelled():
            samples = next(segments, None)
            if samples is None or cancelled():
                break
            if not samples.size:
                continue
            if output is None:
                if not begin_output():
                    return
                output = open_output(sd, sample_rate, output_id)
            if output.rate != sample_rate:
                samples = soxr.resample(samples, sample_rate, output.rate, quality='LQ')
            output.write(samples, cancelled)
        if cancelled():
            return
        if output is None:
            raise PlaybackError('声音合成没有产生可播放的音频。')
        result = output.result()
        completed = True
        return result
    finally:
        if output is not None:
            output.close(cancelled() or not completed)


def play_test_tone(volume, cancelled, *, output_id=None, begin_output=lambda: True):
    import numpy as np

    sample_rate = 24000
    seconds = np.arange(sample_rate * 2 // 5) / sample_rate
    fade = np.minimum(np.minimum(seconds, seconds[-1] - seconds) / .03, 1)
    samples = (np.sin(2 * np.pi * 520 * seconds) * fade * (.18 * volume)).astype(np.float32)
    return play_pcm((samples,), sample_rate, cancelled, output_id=output_id, begin_output=begin_output)


def output_devices(sd):
    try:
        hosts = sd.query_hostapis()
        devices = []
        for index, info in enumerate(sd.query_devices()):
            if info['max_output_channels'] > 0:
                host, name = hosts[info['hostapi']]['name'], info['name']
                identifier = sha256(f'{host}\0{name}'.encode('utf-8')).hexdigest()[:24]
                devices.append({'index': index, 'id': identifier, 'name': name[:200], 'host': host,
                                'rate': round(info['default_samplerate']), 'channels': info['max_output_channels']})
        # PortAudio's global default can be the legacy MME mapper. Prefer the
        # shared WASAPI endpoint so the displayed name is the Windows device.
        wasapi = next((host['default_output_device'] for host in hosts
                       if 'wasapi' in host['name'].casefold()), -1)
        default = wasapi if any(device['index'] == wasapi for device in devices) else sd.default.device[1]
    except (sd.PortAudioError, ValueError, IndexError) as error:
        raise PlaybackError('无法读取 Windows 音频输出设备，请检查系统声音设置。') from error
    counts = {}
    for device in devices:
        counts[device['id']] = counts.get(device['id'], 0) + 1
    return [{**device, 'default': device['index'] == default, 'selectable': counts[device['id']] == 1}
            for device in devices]


def open_output(sd, sample_rate, output_id=None):
    devices = output_devices(sd)
    matches = [device for device in devices if device['id'] == output_id] if output_id else [
        device for device in devices if device['default']]
    if len(matches) != 1:
        raise PlaybackError('所选扬声器或耳机不可用，请在声音设置重新选择。' if output_id else
                            'Windows 没有可用的默认音频输出，请在声音设置选择扬声器或耳机。')
    device, = matches
    name = device['name']
    for rate in dict.fromkeys((device['rate'], sample_rate)):
        for channels in (count for count in (2, 1) if count <= device['channels']):
            for dtype in ('float32', 'int16'):
                options = {'device': device['index'], 'samplerate': rate, 'channels': channels, 'dtype': dtype}
                try:
                    sd.check_output_settings(**options)
                    stream = sd.RawOutputStream(**options, blocksize=0)
                    try:
                        stream.start()
                    except BaseException:
                        stream.close()
                        raise
                    return PcmOutput(stream, name, rate, channels, dtype)
                except sd.PortAudioError:
                    continue
    raise PlaybackError(f'无法打开 Windows 音频输出「{name}」，请检查连接和系统声音设置。')


class PcmOutput:
    def __init__(self, stream, device, rate, channels, dtype):
        self.stream, self.device, self.rate, self.channels = stream, device, rate, channels
        self.dtype = dtype
        self.frames = 0
        self.has_signal = False

    def write(self, samples, cancelled):
        import numpy as np

        if self.dtype == 'int16':
            samples = np.rint(np.clip(samples, -1, 32767 / 32768) * 32768).astype('<i2')
        else:
            samples = samples.astype('<f4', copy=False)
        if self.channels == 2:
            samples = samples.repeat(2)
        block = max(1, self.rate // 40) * self.channels
        for offset in range(0, len(samples), block):
            if cancelled():
                return
            chunk = samples[offset:offset + block]
            self.stream.write(chunk.tobytes())
            self.frames += len(chunk) // self.channels
            self.has_signal = self.has_signal or bool(np.any(chunk))

    def result(self):
        if not self.has_signal:
            raise PlaybackError('声音合成没有产生可听的音频。')
        return {'device': self.device, 'sample_rate': self.rate, 'channels': self.channels, 'frames': self.frames}

    def close(self, aborted):
        try:
            if aborted:
                self.stream.abort()
            else:
                self.stream.stop()
        finally:
            self.stream.close()
