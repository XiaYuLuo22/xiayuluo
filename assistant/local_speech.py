"""Bundled Mandarin Kokoro voice for the Windows desktop."""
from pathlib import Path
import re
from threading import Lock


MODEL_DIR = Path(__file__).resolve().with_name('local-voice-model')
VOICE_NAME = '夏鱼洛 · 本地清亮女声'
VOICE_ID = 'kokoro-v1.1-zh-zf_028'
SPEAKER_ID = 20
SAMPLE_RATE = 24000
RULES = ('phone-zh.fst', 'date-zh.fst', 'number-zh.fst')
LEXICONS = ('lexicon-us-en.txt', 'lexicon-zh.txt')
MODEL_FILES = ('model.int8.onnx', 'voices.bin', 'tokens.txt', *RULES, *LEXICONS)


class LocalSpeechError(ValueError):
    """A local voice error safe to show in settings."""


class LocalVoice:
    def __init__(self, directory=MODEL_DIR):
        self.directory = Path(directory)
        self.available = all((self.directory / name).is_file() for name in MODEL_FILES)
        self.lock = Lock()
        self.model = None
        self.config = None

    def _load(self):
        import sherpa_onnx

        directory = self.directory
        config = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                model=str(directory / 'model.int8.onnx'), voices=str(directory / 'voices.bin'),
                tokens=str(directory / 'tokens.txt'),
                lexicon=','.join(str(directory / name) for name in LEXICONS)), num_threads=2, provider='cpu'),
            rule_fsts=','.join(str(directory / name) for name in RULES), max_num_sentences=1)
        if not config.validate():
            raise LocalSpeechError('本地音色模型不完整，请重新安装 Windows 测试包。')
        model = sherpa_onnx.OfflineTts(config)
        if model.sample_rate != SAMPLE_RATE or not 0 <= SPEAKER_ID < model.num_speakers:
            raise LocalSpeechError('随包音色的格式与当前版本不兼容。')
        self.config = sherpa_onnx.GenerationConfig()
        self.config.sid, self.config.speed, self.config.silence_scale = SPEAKER_ID, 1.04, .44
        self.model = model

    def segments(self, text, cancelled):
        import numpy as np

        if not self.available:
            raise LocalSpeechError('未找到本地音色，请使用包含音色的 Windows 安装包。')
        for sentence in re.findall(r'[^。！？!?；;]{1,40}[。！？!?；;]*', text):
            if not sentence.strip():
                continue
            with self.lock:
                if cancelled():
                    return
                if self.model is None:
                    try:
                        self._load()
                    except (ImportError, OSError, RuntimeError):
                        raise LocalSpeechError('本地音色加载失败，请检查安装包中的声音组件。') from None
                if cancelled():
                    return
                audio = self.model.generate(sentence.strip(), self.config, lambda *_: int(not cancelled()))
            if cancelled():
                return
            samples = np.asarray(audio.samples, dtype=np.float32)
            if (audio.sample_rate != SAMPLE_RATE or samples.ndim != 1
                    or samples.size > SAMPLE_RATE * 30 or not np.all(np.isfinite(samples))):
                raise LocalSpeechError('本地音色生成了无效音频。')
            peak = float(np.max(np.abs(samples), initial=0))
            if peak > 0:
                yield samples * min(2.0, .92 / peak)
