"""Native reply playback. All Windows SAPI calls stay on one owned COM thread."""
from dataclasses import dataclass, field
import importlib.util
import json
from locale import windows_locale
import math
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from textwrap import wrap
from threading import Condition, Event, RLock, Thread
import time
from typing import Callable
from uuid import uuid4

from .azure_speech import AZURE_VOICE_ID, AZURE_VOICE_NAME, AzureSpeechConfig, AzureSpeechError, AzureSpeechVoice
from .character_voice import (CHARACTER_VOICE_DIR, CHARACTER_VOICE_ID, CHARACTER_VOICE_NAME,
                              CharacterVoice, PlaybackError, output_devices, play_pcm, play_test_tone)


DEFAULT_RATE = 180
DEFAULT_VOLUME = 1.0
MUTED_OUTPUT = '朗读音量为 0%，请在声音设置提高音量。'
HAN_TEXT = re.compile(r'[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]')


def _rate(value):
    if type(value) is not int or not 80 <= value <= 300:
        raise ValueError('朗读语速必须为80至300之间的整数。')
    return value


def _volume(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError('朗读音量必须为0至1之间的有限数值。')
    return float(value)


def _languages(raw):
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    languages = []
    for item in raw[:16]:
        if isinstance(item, bytes):
            item = item.decode('utf-8', errors='ignore')
        if not isinstance(item, str):
            continue
        # Some system voice metadata prefixes a language tag with its byte length.
        item = item.strip(' ' + ''.join(map(chr, range(32)))).replace('_', '-')
        if re.fullmatch(r'[A-Za-z0-9-]{1,32}', item) and item not in languages:
            languages.append(item)
    return languages


def _voice_options(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) > 256:
        raise ValueError('系统声音列表无效，请检查本机语音设置。')
    voices, identifiers = [], set()
    for value in raw:
        if not isinstance(value, dict):
            continue
        identifier, name = value.get('id'), value.get('name')
        if (not isinstance(identifier, str) or not identifier or len(identifier) > 1024
                or any(ord(char) < 32 or ord(char) == 127 for char in identifier)
                or identifier in identifiers or not isinstance(name, str)):
            continue
        name = re.sub(r'\s+', ' ', name).strip()[:200]
        if not name:
            continue
        languages = _languages(value.get('languages', []))
        chinese = value.get('chinese')
        if type(chinese) is not bool:
            chinese = (any(tag.casefold().split('-')[0] in {'zh', 'cmn', 'yue'} for tag in languages)
                       or any(token in name.casefold() for token in ('chinese', 'mandarin', '中文', '普通话')))
        source = {CHARACTER_VOICE_ID: 'bundled-character', AZURE_VOICE_ID: 'azure-speech'}.get(identifier, 'installed-system')
        voices.append({'id': identifier, 'name': name, 'languages': languages, 'chinese': chinese,
                       'local': identifier != AZURE_VOICE_ID, 'source': source})
        identifiers.add(identifier)
    return voices


def speech_text(text, limit=3000):
    """Read prose, not Markdown syntax, executable samples, or tracking URLs."""
    text = re.sub(r'```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)', '，代码内容已省略。', text)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'https?://[^\s<>]+', '', text)
    text = re.sub(r'<[^>]*>', '', text)
    text = re.sub(r'^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)', '', text, flags=re.MULTILINE)
    text = re.sub(r'[`*_~|]', '', text)
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    truncated = len(text) > limit
    if truncated:
        text = text[:limit].rstrip() + '。回复较长，剩余内容请查看文字。'
    return text, truncated


@dataclass(eq=False)
class SpeechTicket:
    spoken_text: str
    source: str
    truncated: bool = False
    done: Event = field(default_factory=Event)
    cancelled: bool = False
    error: str = ''
    play_when: Callable[[], bool] | None = None


class _SystemDriver:
    """Synthesize with Windows SAPI and play its PCM through the chosen endpoint."""
    sample_rate = 24000
    # SpeechAudioFormatType.SAFT24kHz16BitMono and SpeechVoiceSpeakFlags.
    SAPI_FORMAT = 26
    ASYNC_PLAIN_TEXT = 1 | 16
    PURGE = 2

    def __init__(self):
        import pythoncom
        from win32com.client.dynamic import Dispatch

        self.com = pythoncom
        self.dispatch = Dispatch
        self.com.CoInitialize()
        try:
            self.engine = self.dispatch('SAPI.SpVoice')
            self.engine.AllowAudioOutputFormatChangesOnNextSet = False
        except Exception:
            self.engine = None
            self.com.CoUninitialize()
            raise

    def _tokens(self):
        tokens = self.engine.GetVoices()
        return (tokens.Item(index) for index in range(min(tokens.Count, 256)))

    def voices(self):
        options = []
        for token in self._tokens():
            languages = []
            try:
                for code in token.GetAttribute('Language').split(';'):
                    if re.fullmatch(r'[0-9a-fA-F]{1,8}', code.strip()):
                        locale = windows_locale.get(int(code, 16))
                        if locale:
                            languages.append(locale)
            except self.com.com_error:
                pass
            options.append({'id': token.Id, 'name': token.GetDescription(), 'languages': languages})
        return options

    def select(self, voice_id):
        for token in self._tokens():
            if token.Id == voice_id:
                self.engine.Voice = token
                return
        raise PlaybackError('所选 Windows 音色已不可用，请在声音设置重新选择。')

    def preferences(self, rate, volume):
        self.engine.Rate = round((rate - DEFAULT_RATE) / 15)
        self.engine.Volume = 100
        self.volume = volume

    def render(self, text, cancelled):
        import numpy as np

        if cancelled():
            return
        stream = self.dispatch('SAPI.SpMemoryStream')
        stream.Format.Type = self.SAPI_FORMAT
        self.engine.AudioOutputStream = stream
        deadline = time.monotonic() + 18
        completed = False
        try:
            self.engine.Speak(text, self.ASYNC_PLAIN_TEXT)
            while not cancelled():
                if self.engine.WaitUntilDone(40):
                    completed = True
                    break
                if time.monotonic() >= deadline:
                    raise PlaybackError('Windows 音色合成超时，请试听其他音色。')
        finally:
            if not completed:
                self.engine.Speak('', self.ASYNC_PLAIN_TEXT | self.PURGE)
        if cancelled():
            return
        data = bytes(stream.GetData())
        if stream.Format.Type != self.SAPI_FORMAT or len(data) % 2 or len(data) > self.sample_rate * 2 * 20:
            raise PlaybackError('Windows 音色返回的音频格式无效，请试听其他音色。')
        return np.frombuffer(data, dtype='<i2').astype(np.float32) * (self.volume / 32768)

    def speak(self, text, cancelled, *, output_id=None, begin_output=lambda: True):
        segments = (self.render(chunk, cancelled) for chunk in wrap(text, width=72, break_on_hyphens=False))
        return play_pcm(segments, self.sample_rate, cancelled, output_id=output_id, begin_output=begin_output)

    def close(self):
        self.engine = None
        self.com.CoUninitialize()


class _WindowsDriver:
    def __init__(self, azure):
        self.character, self.system, self.active = None, None, None
        self.azure = AzureSpeechVoice(azure) if not azure.issue else None
        if (CHARACTER_VOICE_DIR / 'model.onnx').is_file():
            try:
                self.character = CharacterVoice()
            except (ImportError, OSError, RuntimeError, ValueError):
                pass
        try:
            self.system = _SystemDriver()
        except Exception:
            if self.character is None:
                raise ValueError('无法加载本地声音，请检查完整安装包或 Windows 中文语音。') from None

    def voices(self):
        options = []
        if self.character is not None:
            options.append({'id': CHARACTER_VOICE_ID, 'name': CHARACTER_VOICE_NAME,
                            'languages': ['zh-CN', 'en'], 'chinese': True})
        if self.system is not None:
            try:
                options.extend(self.system.voices())
            except Exception:
                if not options:
                    raise
        if self.azure is not None:
            options.append({'id': AZURE_VOICE_ID, 'name': AZURE_VOICE_NAME,
                            'languages': ['zh-CN'], 'chinese': True})
        return options

    def select(self, voice_id):
        self.active = {CHARACTER_VOICE_ID: self.character, AZURE_VOICE_ID: self.azure}.get(voice_id, self.system)
        if self.active is self.system:
            self.system.select(voice_id)

    def preferences(self, rate, volume):
        self.active.preferences(rate, volume)

    def speak_output(self, text, cancelled, output_id, begin_output):
        return self.active.speak(text, cancelled, output_id=output_id, begin_output=begin_output)

    def close(self):
        if self.system is not None:
            self.system.close()


class NativeSpeech:
    BACKGROUND_SOURCES = {'proactive', 'autonomy', 'greeting', 'companion'}

    def __init__(self, data_dir, *, platform=None, driver_factory=None, azure=None):
        self.path = Path(data_dir) / 'speech.json'
        self.output_path = self.path.with_name('speech-output.json')
        self.platform = platform or sys.platform
        self.azure = azure or AzureSpeechConfig()
        self.lock = RLock()
        self.condition = Condition(self.lock)
        self.enabled = True
        self.voice_id = ''
        self.rate, self.volume = DEFAULT_RATE, DEFAULT_VOLUME
        self._voice_options = []
        self.personalization_available = False
        self._invalid_configuration = False
        self.generation = 0
        self.available = False
        self.phase, self.message, self.reason = 'off', '回复朗读尚未就绪。', ''
        self.warning = ''
        self.active = self.pending = None
        self.closing = False
        self.thread = None
        self.activity_callback = None
        self.background_blocked = False
        self.truncated = False
        self.output = {}
        self.output_error = ''
        self.output_id = None
        self.output_warning = ''
        self.playing_audio = False
        self.ready = Event()
        self._load()
        self._load_output()
        if driver_factory is None:
            if self.platform != 'win32':
                self.reason = '系统回复朗读仅在 Windows 原生 App 中运行；浏览器/云端不播放电脑声音。'
            elif (not (CHARACTER_VOICE_DIR / 'model.onnx').is_file()
                  and not all(importlib.util.find_spec(name) for name in ('win32com', 'pythoncom'))):
                self.reason = '本地语音未安装，请使用含角色音色的 Windows 安装包。'
            else:
                driver_factory = lambda: _WindowsDriver(self.azure)
        if driver_factory is not None:
            self.phase, self.message = 'starting', '正在加载系统中文声音…'
            self.thread = Thread(target=self._run, args=(driver_factory,), name='xiayuluo-system-speech', daemon=True)
            self.thread.start()
        else:
            self.message = self.reason
            self.ready.set()

    def _load(self):
        if not self.path.exists():
            return
        try:
            if self.path.stat().st_size > 16384:
                raise ValueError('oversize')
            config = json.loads(self.path.read_text(encoding='utf-8'))
            if (not isinstance(config, dict) or not {'schema', 'enabled', 'voice_id'} <= set(config)
                    or set(config) - {'schema', 'enabled', 'voice_id', 'rate', 'volume'}
                    or type(config['schema']) is not int or config['schema'] != 1 or type(config['enabled']) is not bool
                    or not isinstance(config['voice_id'], str) or len(config['voice_id']) > 1024):
                raise ValueError('invalid')
            rate = _rate(config.get('rate', DEFAULT_RATE))
            volume = _volume(config.get('volume', DEFAULT_VOLUME))
            self.enabled, self.voice_id = config['enabled'], config['voice_id']
            self.rate, self.volume = rate, volume
        except (OSError, ValueError, TypeError):
            self.enabled = False
            self._invalid_configuration = True
            self.warning = '朗读配置损坏，已关闭自动朗读；请在设置重新选择。'

    def _save(self, enabled, voice_id, rate=DEFAULT_RATE, volume=DEFAULT_VOLUME):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        config = {'schema': 1, 'enabled': enabled, 'voice_id': voice_id}
        if rate != DEFAULT_RATE or volume != DEFAULT_VOLUME:
            config.update(rate=rate, volume=volume)
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', prefix='.speech-', suffix='.tmp',
                                    dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(config, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            if self._invalid_configuration and self.path.exists():
                if self.path.is_symlink() or not self.path.is_file():
                    raise OSError('Invalid configuration is not a regular file.')
                # Only an explicit settings action repairs a broken config. Keep
                # its original bytes under an exclusive name before replacing it.
                backup = self.path.with_name('speech.invalid-' + uuid4().hex + '.json')
                os.link(self.path, backup, follow_symlinks=False)
            os.replace(temporary, self.path)
            self._invalid_configuration = False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _load_output(self):
        try:
            with self.output_path.open('rb') as source:
                raw = source.read(513)
            if len(raw) > 512:
                raise ValueError('invalid output settings')
            device = json.loads(raw)['device']
            if device is not None and (not isinstance(device, str) or not re.fullmatch(r'[a-f0-9]{24}', device)):
                raise ValueError('invalid output device')
            self.output_id = device
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self.output_warning = '音频输出设置无法读取，请重新选择扬声器或耳机。'

    def outputs(self):
        if self.platform != 'win32':
            raise ValueError('输出设备选择仅在 Windows App 可用。')
        try:
            import sounddevice as sd
        except (ImportError, OSError) as error:
            raise ValueError('Windows 音频输出组件暂不可用。') from error
        devices = output_devices(sd)
        with self.lock:
            return {'items': [{key: item[key] for key in ('id', 'name', 'host', 'default', 'selectable')}
                              for item in devices], 'selected': self.output_id, 'warning': self.output_warning}

    def configure_output(self, device):
        if self.platform != 'win32':
            raise ValueError('输出设备选择仅在 Windows App 可用。')
        with self.condition:
            if device is not None and not any(item['id'] == device and item['selectable']
                                               for item in self.outputs()['items']):
                raise ValueError('所选扬声器或耳机不可用，请刷新设备后重新选择。')
            temporary = None
            try:
                self.output_path.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile('w', encoding='utf-8', dir=self.output_path.parent,
                                        prefix='.speech-output-', delete=False) as output:
                    temporary = Path(output.name)
                    json.dump({'device': device}, output)
                    output.flush()
                    os.fsync(output.fileno())
                temporary.replace(self.output_path)
            except OSError as error:
                raise ValueError('无法保存音频输出设备。') from error
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            self.output_id, self.output_warning = device, ''
            self.output, self.output_error = {}, ''
            self.generation += 1
            self._cancel_locked()
            self.condition.notify_all()
            return self.status()

    def status(self):
        with self.lock:
            chinese = next((voice for voice in self._voice_options if voice['chinese'] and voice['local']), {})
            selected = self.voice_id or chinese.get('id', '')
            voice = next((voice for voice in self._voice_options if voice['id'] == selected), {})
            state = {'available': self.available, 'enabled': self.enabled, 'speaking': self.active is not None,
                     'playing_audio': self.playing_audio,
                     'phase': self.phase, 'message': self.warning or self.message, 'reason': self.reason,
                     'engine': {CHARACTER_VOICE_ID: 'character', AZURE_VOICE_ID: 'azure'}.get(selected, 'system'),
                     'voice_id': self.voice_id,
                     'voice_name': voice.get('name', AZURE_VOICE_NAME if selected == AZURE_VOICE_ID else ''),
                     'chinese_fallback': chinese.get('name', '') if voice and not voice['chinese'] else '',
                     'voices': self.voices(), 'rate': self.rate, 'volume': self.volume,
                     'personalization_available': self.personalization_available,
                     'truncated': self.truncated, 'generation': self.generation, 'output': dict(self.output),
                     'output_id': self.output_id,
                     'output_error': self.output_error or self.output_warning or (MUTED_OUTPUT if self.enabled and not self.volume else '')}
            if self.platform == 'win32':
                state['azure_speech'] = self.azure.status()
                if selected == AZURE_VOICE_ID and self.enabled and not self.output:
                    state['output_error'] = state['output_error'] or self.azure.issue
            return state

    def voices(self):
        """Cached installed voices; never call a COM driver from an API thread."""
        with self.lock:
            return [{**voice, 'languages': list(voice['languages'])} for voice in self._voice_options]

    def set_activity_callback(self, callback):
        with self.lock:
            self.activity_callback = callback

    def block_background(self, blocked):
        with self.condition:
            self.background_blocked = blocked
            if blocked:
                for source in self.BACKGROUND_SOURCES:
                    self._cancel_locked(source)

    def configure(self, enabled, voice_id=None, rate=None, volume=None, *, confirm_azure=False):
        if type(enabled) is not bool:
            raise ValueError('朗读开关必须是布尔值。')
        with self.condition:
            selected = self.voice_id if voice_id is None else voice_id
            if not isinstance(selected, str) or len(selected) > 1024:
                raise ValueError('音色编号格式不正确。')
            known = selected in {voice['id'] for voice in self._voice_options}
            if selected == AZURE_VOICE_ID:
                if selected != self.voice_id and confirm_azure is not True:
                    raise ValueError('请先确认启用微软晓伊，朗读文本将发给 Azure Speech。')
                if (enabled or selected != self.voice_id) and (self.azure.issue or not known):
                    raise ValueError(self.azure.issue or '请在 Windows App 中启用微软晓伊。')
            elif selected and not known:
                raise ValueError('未找到该音色，请刷新后选择。')
            selected_rate = self.rate if rate is None else _rate(rate)
            selected_volume = self.volume if volume is None else _volume(volume)
            if ((rate is not None or volume is not None) and not self.personalization_available):
                raise ValueError('当前系统驱动不支持语速和音量设置；原设置保持不变。')
            try:
                self._save(enabled, selected, selected_rate, selected_volume)
            except OSError as error:
                raise ValueError('无法保存朗读设置，原设置保持不变。') from error
            if (enabled, selected, selected_rate, selected_volume) != (self.enabled, self.voice_id, self.rate, self.volume):
                self.generation += 1
                self._cancel_locked()
                self.output = {}
                self.output_error = ''
            self.enabled, self.voice_id = enabled, selected
            self.rate, self.volume = selected_rate, selected_volume
            self.warning = ''
            self.message = '朗读设置已保存，下次新回复播放时生效。' if enabled else '回复朗读已关闭；不会重播旧回复。'
            self.condition.notify_all()
            return self.status()

    def say(self, text, *, source='chat', expected_generation=None, play_when=None):
        if not isinstance(text, str) or len(text) > 100000:
            raise ValueError('朗读文本过长或格式不正确。')
        cleaned, truncated = speech_text(text)
        if not cleaned:
            raise ValueError('本轮没有可朗读的正文。')
        with self.condition:
            if expected_generation is not None and (type(expected_generation) is not int or expected_generation != self.generation):
                raise ValueError('朗读状态已改变，旧回复不会继续播放。')
            if self.background_blocked and source in self.BACKGROUND_SOURCES and not (source == 'companion' and play_when):
                raise ValueError('麦克风开启时，后台提示仅显示文字。')
            if self.closing or (not self.enabled and source not in ('preview', 'output-test')):
                raise ValueError('回复朗读已关闭。')
            if not self.volume:
                raise ValueError(MUTED_OUTPUT)
            if not self.available:
                raise ValueError(self.reason or self.message)
            if (source != 'output-test' and self.voice_id == AZURE_VOICE_ID
                    and not any(voice['id'] == AZURE_VOICE_ID for voice in self._voice_options)):
                raise ValueError(self.azure.issue or '微软晓伊不可用，请检查声音设置。')
            self._cancel_locked()
            ticket = SpeechTicket(cleaned, source, truncated, play_when=play_when)
            self.pending = ticket
            self.truncated = truncated
            self.output = {}
            self.output_error = ''
            self.phase = 'queued'
            self.message = '播放设备测试已排队。' if source == 'output-test' else '回复已加入本机朗读；可随时停止。'
            self.condition.notify_all()
            return ticket

    def _cancel_locked(self, source=None):
        for name in ('active', 'pending'):
            ticket = getattr(self, name)
            if ticket is not None and (source is None or ticket.source == source):
                ticket.cancelled = True
                if name == 'pending':
                    ticket.done.set()
                    self.pending = None
        if self.active is None and self.pending is None and self.available:
            self.phase = 'idle'

    def stop(self, source=None):
        with self.condition:
            if source is None:
                self.generation += 1
            if source is None or any(ticket is not None and ticket.source == source for ticket in (self.active, self.pending)):
                self._cancel_locked(source)
                self.message = '朗读已停止；不会重播旧回复。'
            self.condition.notify_all()
            return self.status()

    def close(self):
        with self.condition:
            self.closing = True
            self.generation += 1
            self._cancel_locked()
            self.condition.notify_all()
        if self.thread:
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                raise RuntimeError('系统朗读仍在停止，请稍后退出。')
        with self.lock:
            self.available = False
            self.phase, self.message = 'off', '系统朗读已退出。'

    def _run(self, factory):
        driver = None
        try:
            driver = factory()
            voices = _voice_options(driver.voices())
            by_id = {voice['id']: voice for voice in voices}
            chinese = next((voice for voice in voices if voice['chinese'] and voice['local']), None)
            if not chinese:
                raise ValueError('缺少 Windows 系统本地中文声音，请在系统语言/语音设置中安装中文声音。')
            with self.condition:
                self._voice_options = voices
                self.personalization_available = callable(getattr(driver, 'preferences', None))
                if (not self.personalization_available
                        and (self.rate != DEFAULT_RATE or self.volume != DEFAULT_VOLUME)):
                    raise ValueError('当前系统驱动无法应用已保存的语速和音量，原配置保留。')
                if self.voice_id and self.voice_id not in by_id:
                    if self.voice_id == AZURE_VOICE_ID:
                        self.warning = self.azure.issue or '微软晓伊不可用，请检查声音设置。'
                    else:
                        self.warning = '先前的音色不可用，已使用默认中文声音。'
                        self.voice_id = ''
                self.available = True
                self.phase, self.message = 'idle', '声音已就绪，可试听或自动朗读回复。'
                self.ready.set()
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closing or self.pending is not None)
                    if self.closing:
                        break
                    ticket, self.pending = self.pending, None
                    self.active = ticket
                    voice_id = self.voice_id or chinese['id']
                    tone = ticket.source == 'output-test'
                    voice = by_id.get(voice_id, chinese)
                    if not voice['chinese'] and HAN_TEXT.search(ticket.spoken_text):
                        voice = chinese
                        voice_id = voice['id']
                    rate, volume, output_id = self.rate, self.volume, self.output_id
                    callback = self.activity_callback
                    self.phase = 'speaking'
                    self.message = '正在准备播放测试音。' if tone else '正在准备朗读。'
                output = None

                def cancelled():
                    return ticket.cancelled or self.closing

                def begin_output():
                    if cancelled() or (ticket.play_when is not None and not ticket.play_when()):
                        ticket.cancelled = True
                        return False
                    if callback:
                        callback(True)
                    with self.lock:
                        self.playing_audio = True
                        if tone:
                            self.message = '正在播放测试音。'
                        else:
                            self.message = f'正在使用{voice["name"]}朗读。'
                    return True

                try:
                    if tone and not cancelled():
                        output = play_test_tone(volume, cancelled, output_id=output_id, begin_output=begin_output)
                        if output:
                            output['kind'] = 'tone'
                    elif not cancelled():
                        driver.select(voice_id)
                        if self.personalization_available:
                            driver.preferences(rate, volume)
                        if not cancelled():
                            if hasattr(driver, 'speak_output'):
                                output = driver.speak_output(ticket.spoken_text, cancelled, output_id, begin_output)
                            elif begin_output():
                                output = driver.speak(ticket.spoken_text, cancelled)
                        if output:
                            output['voice_name'] = voice['name']
                except (AzureSpeechError, PlaybackError) as error:
                    if not ticket.cancelled:
                        ticket.error = str(error)
                except Exception:
                    if not ticket.cancelled:
                        ticket.error = '测试音播放失败，请检查 Windows 的音频输出。' if tone else {
                            AZURE_VOICE_ID: '微软晓伊朗读失败，请检查音频输出和 Azure Speech 配置。',
                            CHARACTER_VOICE_ID: '夏鱼洛音色播放失败，请检查 Windows 的默认音频输出。',
                        }.get(voice_id, '系统朗读失败，请检查系统中文声音和音频输出设备。')
                finally:
                    if self.playing_audio and callback:
                        # Let the last output buffers drain before re-enabling ASR.
                        time.sleep(.3)
                        try:
                            callback(False)
                        except Exception:
                            pass
                    with self.condition:
                        self.playing_audio = False
                        self.active = None
                        if self.pending is None:
                            self.phase = 'idle'
                            if ticket.error:
                                self.message = ticket.error
                            elif ticket.cancelled:
                                self.message = '朗读已停止。'
                            elif tone:
                                self.message = f'测试音已送到「{output["device"]}」。'
                            else:
                                self.message = '朗读完成；长回复剩余部分请查看文字。' if ticket.truncated else '朗读完成。'
                            if not ticket.cancelled:
                                self.output = output or {}
                                self.output_error = ticket.error
                        ticket.done.set()
        except Exception as error:
            with self.condition:
                self.available = False
                self.phase = 'error'
                self.reason = str(error) if isinstance(error, ValueError) else '无法加载系统中文声音，请检查系统语音和音频设备。'
                self.message = self.reason
                self._cancel_locked()
        finally:
            if driver:
                try:
                    driver.close()
                except Exception:
                    pass
            self.ready.set()
