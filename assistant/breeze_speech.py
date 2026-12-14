"""Opt-in Windows playback for the selected Breeze Blue voice."""
import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from threading import Event

import httpx

from .speech_output import PlaybackError, output_devices, play_pcm, play_test_tone


VOICE_ID = 'voc_u3nxkd5578wc'
VOICE_NAME = '大肥鱼·机灵版'
SAMPLE_RATE = 24000
VOICE_URL = f'https://api.breeze.blue/v1/text-to-speech/{VOICE_ID}/stream'
PREVIEW = '嗨，回来啦。我是夏鱼洛。今天有碰到什么好玩的事吗？'
MAX_PCM_BYTES = SAMPLE_RATE * 2 * 180


class BreezeError(ValueError):
    """Synthesis failed with a message suitable for the local status panel."""


def spoken_text(text):
    text = re.sub(r'```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)', '，代码内容已省略。', text)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'https?://[^\s<>]+|<[^>]*>', '', text)
    text = re.sub(r'^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)', '', text, flags=re.MULTILINE)
    text = re.sub(r'[`*_~|\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    text = ' '.join(text.split())
    return text if len(text) <= 1000 else text[:980].rstrip() + '。其余内容请看文字。'


async def synthesize(text, key, *, transport=None):
    try:
        async with asyncio.timeout(25), httpx.AsyncClient(transport=transport, follow_redirects=False,
                timeout=httpx.Timeout(12, connect=5)) as client:
            async with client.stream('POST', VOICE_URL, params={'output_format': 'pcm'},
                    headers={'xi-api-key': key}, json={'text': text, 'language_code': 'zh'}) as response:
                if response.status_code in (401, 403):
                    raise BreezeError('Breeze Blue 拒绝了 API Key，请检查密钥和音色权限。')
                if response.status_code in (402, 429):
                    raise BreezeError('Breeze Blue 额度或调用频率受限，请查看服务商控制台。')
                if response.status_code != 200:
                    raise BreezeError(f'Breeze Blue 合成失败（HTTP {response.status_code}）。')
                media = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                if media not in ('audio/pcm', 'audio/x-pcm', 'application/octet-stream', 'audio/raw'):
                    raise BreezeError('Breeze Blue 返回了非 PCM 音频，朗读已停止。')
                audio = bytearray()
                async for chunk in response.aiter_bytes(32768):
                    if len(audio) + len(chunk) > MAX_PCM_BYTES:
                        raise BreezeError('Breeze Blue 返回的音频过长，朗读已停止。')
                    audio.extend(chunk)
                if len(audio) < 2 or len(audio) % 2:
                    raise BreezeError('Breeze Blue 返回的音频不完整。')
                return bytes(audio)
    except (TimeoutError, httpx.TimeoutException) as error:
        raise BreezeError('连接 Breeze Blue 超时，文字回复仍可查看。') from error
    except httpx.RequestError as error:
        raise BreezeError('无法连接 Breeze Blue，请检查网络后重试。') from error


def play_audio(pcm, output_id, cancelled):
    if pcm is None:
        return play_test_tone(1.0, cancelled, output_id=output_id)
    import numpy as np

    samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768
    return play_pcm((samples,), SAMPLE_RATE, cancelled, output_id=output_id)


@dataclass
class Playback:
    text: str
    source: str
    output_id: str | None
    cancelled: Event = field(default_factory=Event)


class BreezeSpeech:
    def __init__(self, directory, key, *, ready, begin_output, end_output, platform=None,
                 transport=None, player=play_audio):
        self.path = Path(directory) / 'breeze-speech.json'
        self._key = key
        self.ready, self.begin_output, self.end_output = ready, begin_output, end_output
        self.platform = platform or sys.platform
        self.transport, self.player = transport, player
        self.enabled, self.output_id = False, None
        self.generation = 0
        self.job = self.task = None
        self.phase, self.message, self.output = 'idle', '', None
        try:
            previous = self._read(self.path)
            if previous is not None:
                if previous.get('schema') != 1 or type(previous.get('enabled')) is not bool:
                    raise ValueError('Invalid speech settings')
                self.output_id = self._device_id(previous.get('device'))
                self.enabled = previous['enabled']
            else:
                previous = self._read(self.path.with_name('speech-output.json'))
                if previous is not None:
                    self.output_id = self._device_id(previous.get('device'))
        except (OSError, TypeError, ValueError):
            self.message = '朗读设置无法读取，请重新选择播放设备和朗读开关。'

    @staticmethod
    def _device_id(value):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{24}', value)):
            raise ValueError('播放设备标识无效。')
        return value

    @staticmethod
    def _read(path):
        try:
            with path.open('rb') as stream:
                raw = stream.read(1025)
        except FileNotFoundError:
            return None
        if len(raw) > 1024:
            raise ValueError('Invalid speech settings')
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('Invalid speech settings')
        return value

    def _save(self, enabled, output_id):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile('w', encoding='utf-8', dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump({'schema': 1, 'enabled': enabled, 'device': output_id}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.enabled, self.output_id = enabled, output_id

    @property
    def available(self):
        return self.platform == 'win32' and self.ready()

    @property
    def key_ready(self):
        return bool(re.fullmatch(r'brz_[!-~]{1,240}', self._key))

    @property
    def key_issue(self):
        return ('BREEZE_API_KEY 格式不正确，请核对 Breeze Blue 的 API Key。' if self._key else
                '请在本机 .env 填写 BREEZE_API_KEY，再重启夏鱼洛。')

    def status(self):
        return {'available': self.available, 'enabled': self.enabled, 'key_ready': self.key_ready,
                'provider': 'Breeze Blue', 'voice_name': VOICE_NAME, 'voice_id': VOICE_ID,
                'busy': self.job is not None, 'phase': self.phase, 'output': self.output,
                'output_id': self.output_id,
                'message': self.message or ('' if self.key_ready else self.key_issue)}

    def outputs(self):
        try:
            import sounddevice
        except (ImportError, OSError) as error:
            raise PlaybackError('Windows 音频输出组件暂不可用。') from error
        return [{name: device[name] for name in ('id', 'name', 'host', 'default', 'selectable')}
                for device in output_devices(sounddevice)]

    async def configure(self, enabled, *, confirm):
        if enabled and not confirm:
            raise ValueError('请确认将要朗读的文字发送给 Breeze Blue。')
        if enabled and not self.key_ready:
            raise ValueError(self.key_issue)
        self._save(enabled, self.output_id)
        await self.stop()
        self.message = '已开启大肥鱼·机灵版朗读。' if enabled else '朗读已关闭。'
        return self.status()

    async def select_output(self, output_id):
        if output_id is not None:
            items = await asyncio.to_thread(self.outputs)
            if not any(item['id'] == output_id and item['selectable'] for item in items):
                raise PlaybackError('播放设备已不可用，请刷新后重新选择。')
        self._save(self.enabled, output_id)
        await self.stop()
        self.output = None
        self.message = '已保存播放设备。'
        return self.status()

    def say(self, text, *, source, generation=None):
        if not self.available:
            raise ValueError('请在 Windows 原生 App 内使用朗读。')
        if generation is not None and generation != self.generation:
            return
        if self.job is not None:
            raise ValueError('当前声音还在播放或生成，请先停止。')
        if source != 'tone' and not self.key_ready:
            raise ValueError(self.key_issue)
        if source not in ('preview', 'tone') and not self.enabled:
            return
        text = spoken_text(text)
        if not text and source != 'tone':
            return
        self.job = Playback(text, source, self.output_id)
        self.phase, self.message, self.output = 'queued', '声音已排队。', None
        self.task = asyncio.create_task(self._play(self.job))

    async def stop(self, source=None):
        if source is None:
            self.generation += 1
        if self.job is not None and (source is None or self.job.source == source):
            self.job.cancelled.set()
            if self.phase == 'synthesizing':
                self.task.cancel()
            await asyncio.shield(self.task)
        return self.status()

    async def _play(self, job):
        active = False
        try:
            if job.cancelled.is_set() or not self.available:
                return
            data = None
            if job.source != 'tone':
                self.phase, self.message = 'synthesizing', '正在通过 Breeze Blue 合成声音…'
                data = await synthesize(job.text, self._key, transport=self.transport)
            if job.cancelled.is_set() or not self.available:
                return
            if not self.begin_output(job.source):
                self.message = '本机正在识别一句话或检测麦克风，已保留文字。'
                return
            active = True
            self.phase, self.message = 'playing', '正在播放声音…'
            result = await asyncio.to_thread(self.player, data, job.output_id, job.cancelled.is_set)
            if not job.cancelled.is_set():
                if not result:
                    raise PlaybackError('Windows 播放设备没有收到声音。')
                self.output = result
                self.message = f'声音已播放到「{result["device"]}」。'
        except asyncio.CancelledError:
            job.cancelled.set()
        except (BreezeError, PlaybackError) as error:
            self.message = str(error)
        except Exception:
            self.message = '播放声音失败，请检查 Windows 播放设备。'
        finally:
            if active:
                # Drop the last speaker buffers before the microphone can recognize again.
                await asyncio.sleep(.25)
                self.end_output()
            if job.cancelled.is_set():
                self.message = '朗读已停止。'
            self.job = self.task = None
            self.phase = 'idle'
