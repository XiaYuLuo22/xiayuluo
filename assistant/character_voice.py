"""Bundled offline Mandarin voice, with cancellable Windows audio playback."""
from pathlib import Path
import re


CHARACTER_VOICE_ID = 'xiayuluo-local-melo'
CHARACTER_VOICE_DIR = Path(__file__).resolve().with_name('character-voice-model')
CHARACTER_VOICE_NAME = '夏鱼洛 · 清亮普通话'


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

    def speak(self, text, cancelled):
        import sounddevice as sd
        import soxr

        stream = None
        try:
            for sentence in re.findall(r'[^。！？!?；;]{1,48}[。！？!?；;]*', text):
                if cancelled():
                    return
                if not sentence.strip():
                    continue
                samples = self.render(sentence)
                if cancelled():
                    return
                if samples.size == 0:
                    continue
                if stream is None:
                    stream, rate, channels = _open_output(sd, self.sample_rate)
                if rate != self.sample_rate:
                    samples = soxr.resample(samples, self.sample_rate, rate, quality='LQ')
                _write_output(stream, samples, rate, channels, cancelled)
            if stream is None and not cancelled():
                raise ValueError('离线声音没有生成可播放的音频。')
        finally:
            if stream is not None:
                _close_output(stream, cancelled())


def _open_output(sd, sample_rate):
    default = round(sd.query_devices(kind='output')['default_samplerate'])
    for rate in dict.fromkeys((sample_rate, default)):
        for channels in (1, 2):
            options = {'samplerate': rate, 'channels': channels, 'dtype': 'float32'}
            try:
                sd.check_output_settings(**options)
                stream = sd.RawOutputStream(**options, latency='low', blocksize=0)
                try:
                    stream.start()
                except BaseException:
                    stream.close()
                    raise
                return stream, rate, channels
            except sd.PortAudioError:
                continue
    raise ValueError('Windows 当前的默认输出设备无法播放声音。')


def _write_output(stream, samples, rate, channels, cancelled):
    if channels == 2:
        samples = samples.repeat(2)
    block = max(1, rate // 40) * channels
    for offset in range(0, len(samples), block):
        if cancelled():
            return
        stream.write(samples[offset:offset + block].astype('<f4', copy=False).tobytes())


def _close_output(stream, aborted):
    try:
        if aborted:
            stream.abort()
        else:
            stream.stop()
    finally:
        stream.close()
