"""Opt-in Xiaoyi synthesis using the Azure Speech REST API."""
import asyncio
from dataclasses import dataclass, field
import re
from xml.sax.saxutils import escape

import httpx

from .character_voice import PlaybackError, open_output


AZURE_VOICE_ID = 'azure-speech-xiaoyi'
AZURE_VOICE_NAME = '微软晓伊 · Azure Speech'
AZURE_SPEAKER = 'zh-CN-XiaoyiNeural'
SAMPLE_RATE = 24000
MAX_AUDIO_BYTES = SAMPLE_RATE * 2 * 600


class AzureSpeechError(ValueError):
    """A safe description for the settings and playback status."""


@dataclass(frozen=True)
class AzureSpeechConfig:
    region: str = ''
    key: str = field(default='', repr=False)

    @property
    def issue(self):
        if not self.region or not self.key:
            return '请在本机 .env 填写 AZURE_SPEECH_REGION 和 AZURE_SPEECH_KEY，重启后启用微软晓伊。'
        if not re.fullmatch(r'[a-z][a-z0-9]{1,31}', self.region):
            return 'Azure Speech 地区格式无效，请填写资源的地区代码，例如 eastasia。'
        if not re.fullmatch(r'[!-~]{1,512}', self.key):
            return 'Azure Speech 密钥格式无效，请检查本机 .env。'
        return ''

    def status(self):
        issue = self.issue
        return {'voice_id': AZURE_VOICE_ID, 'ready': not issue,
                'message': issue or '已读取 Azure Speech 配置，可以选择晓伊并启用。'}


class AzureSpeechVoice:
    def __init__(self, config):
        self.config = config
        self.rate, self.volume = 180, 1.0

    def preferences(self, rate, volume):
        self.rate, self.volume = rate, volume

    def speak(self, text, cancelled, *, output_id=None, begin_output=lambda: True):
        if cancelled():
            return
        if not self.volume:
            raise PlaybackError('朗读音量为 0%，请在声音设置提高音量。')
        if self.config.issue:
            raise AzureSpeechError(self.config.issue)
        try:
            return asyncio.run(self._cancellable_speech(text, cancelled, output_id, begin_output))
        except httpx.TimeoutException:
            raise AzureSpeechError('微软晓伊连接或合成超时，请检查网络后再试听。') from None
        except httpx.RequestError:
            raise AzureSpeechError('无法连接微软 Azure Speech，请检查网络和地区。') from None

    async def _cancellable_speech(self, text, cancelled, output_id, begin_output):
        task = asyncio.create_task(self._request_speech(text, cancelled, output_id, begin_output))
        try:
            while not task.done() and not cancelled():
                await asyncio.wait((task,), timeout=.05)
            if not cancelled():
                return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _request_speech(self, text, cancelled, output_id, begin_output):
        relative_rate = round(100 * (self.rate / 180 - 1))
        ssml = ('<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="zh-CN">'
                f'<voice name="{AZURE_SPEAKER}"><prosody rate="{relative_rate:+d}%">'
                f'{escape(text)}</prosody></voice></speak>')
        url = f'https://{self.config.region}.tts.speech.microsoft.com/cognitiveservices/v1'
        headers = {'Ocp-Apim-Subscription-Key': self.config.key,
                   'Content-Type': 'application/ssml+xml; charset=utf-8',
                   'X-Microsoft-OutputFormat': 'raw-24khz-16bit-mono-pcm',
                   'User-Agent': 'Xiayuluo'}
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0), follow_redirects=False) as client:
            if cancelled():
                return
            async with client.stream('POST', url, content=ssml.encode('utf-8'), headers=headers) as response:
                if response.status_code in (401, 403):
                    raise AzureSpeechError('微软晓伊鉴权失败，请核对 Azure Speech 密钥、地区和资源权限。')
                if response.status_code == 429:
                    raise AzureSpeechError('Azure Speech 已达到用量或请求速率限制，请检查资源额度。')
                if response.status_code in (408, 504):
                    raise AzureSpeechError('微软晓伊合成超时，请稍后再试。')
                if response.status_code != 200:
                    raise AzureSpeechError(f'微软晓伊合成失败（HTTP {response.status_code}）。')
                content_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                if not (content_type.startswith('audio/') or content_type == 'application/octet-stream'):
                    raise AzureSpeechError('微软晓伊返回了无法播放的音频。')
                return await self._play(response.aiter_bytes(chunk_size=2400), cancelled, output_id, begin_output)

    async def _play(self, chunks, cancelled, output_id, begin_output):
        import numpy as np
        import sounddevice as sd
        import soxr

        output = resampler = None
        length = 0
        completed = False
        try:
            async for chunk in chunks:
                if cancelled():
                    return
                length += len(chunk)
                if len(chunk) % 2 or length > MAX_AUDIO_BYTES:
                    raise AzureSpeechError('微软晓伊返回了无法播放的音频。')
                if output is None:
                    if not begin_output():
                        return
                    output = open_output(sd, SAMPLE_RATE, output_id)
                    if output.rate != SAMPLE_RATE:
                        resampler = soxr.ResampleStream(SAMPLE_RATE, output.rate, 1, dtype='float32', quality='LQ')
                samples = np.frombuffer(chunk, dtype='<i2').astype(np.float32) * (self.volume / 32768)
                if resampler is not None:
                    samples = resampler.resample_chunk(samples)
                output.write(samples, cancelled)
            if cancelled():
                return
            if output is None:
                raise AzureSpeechError('微软晓伊没有返回可播放的音频。')
            if resampler is not None:
                samples = resampler.resample_chunk(np.empty(0, dtype=np.float32), last=True)
                output.write(samples, cancelled)
            if cancelled():
                return
            result = output.result()
            completed = True
            return result
        except (sd.PortAudioError, ValueError) as error:
            if isinstance(error, (AzureSpeechError, PlaybackError)):
                raise
            raise AzureSpeechError('微软晓伊播放失败，请检查 Windows 默认音频输出。') from None
        finally:
            if output is not None:
                output.close(cancelled() or not completed)
