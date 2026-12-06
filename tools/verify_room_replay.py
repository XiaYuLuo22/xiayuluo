"""Verify room feedback using the desktop Vosk listener and a public WAV."""

import hashlib
import json
from pathlib import Path
from queue import Queue
import re
import shutil
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import wave

from playwright.sync_api import expect, sync_playwright
import uvicorn
import vosk

from assistant.config import Settings
from assistant.server import create_app
from assistant.voice import DesktopVoice
from assistant.voice_audio import ASR_RATE, FRAME_MS, VoskPhrase


class ReplayVoice(DesktopVoice):
    def __init__(self, recording, model):
        super().__init__('', '', model=model, autostart=False)
        with wave.open(str(recording), 'rb') as source:
            rate, channels, width, frames = (source.getframerate(), source.getnchannels(), source.getsampwidth(), source.getnframes())
            if not 8000 <= rate <= 96000 or not 1 <= channels <= 8 or width != 2 or not 0 < frames <= 30 * rate:
                raise ValueError('Expected up to 30 seconds of PCM16 audio.')
            self.pcm = source.readframes(frames)
        self.device = {'name': '公开录音回放', 'host': 'PCM', 'sample_rate': rate, 'channels': channels, 'dtype': 'int16'}

    def available(self):
        return True, '用公开录音测试本地识别。'

    def _run(self):
        if not self.diagnostic:
            raise RuntimeError('This test supports local detection only.')
        phrase = VoskPhrase(vosk.KaldiRecognizer(vosk.Model(str(self.model)), ASR_RATE))
        samples = Queue()
        packet_size = self.device['sample_rate'] * FRAME_MS // 1000 * self.device['channels'] * 2
        audio = self.pcm + bytes(2000 // FRAME_MS * packet_size)

        def feed():
            for offset in range(0, len(audio), packet_size):
                samples.put(audio[offset:offset + packet_size])
                if self.stop_event.wait(FRAME_MS / 1000):
                    break

        feeder = Thread(target=feed, daemon=True)
        feeder.start()
        try:
            self._listen(samples, Event(), None, self.device, phrase, None)
        finally:
            self.stop_event.set()
            feeder.join(2)


def verify(recording, model, output):
    vosk.SetLogLevel(-1)
    voice = ReplayVoice(recording, model)
    with TemporaryDirectory(prefix='xiayuluo-replay-') as profile, socket.socket() as listener:
        root = Path(profile)
        app = create_app(Settings(data_dir=str(root / 'data'), training_dir=str(root / 'training'),
                                  api_key='', chat_provider='codex', codex_executable=str(root / 'no-codex')))
        app.state.voice = voice
        listener.bind(('127.0.0.1', 0))
        address = f'http://127.0.0.1:{listener.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
        thread = Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        stage = 'start loopback service'
        try:
            for _ in range(150):
                if server.started:
                    break
                time.sleep(.02)
            assert server.started
            with sync_playwright() as playwright:
                stage = 'open installed Chrome'
                browser = playwright.chromium.launch(executable_path=shutil.which('google-chrome') or shutil.which('chromium'), headless=True)
                page = browser.new_page(viewport={'width': 1440, 'height': 960})
                page.goto(address)
                stage = 'open the replay input'
                page.get_by_role('button', name='本地检测麦克风').click()
                expect(page.locator('#room-mic-device')).to_contain_text('公开录音回放', timeout=20000)
                stage = 'show the received signal level'
                expect(page.locator('#room-mic-level')).to_be_visible(timeout=20000)
                expect(page.locator('#room-mic-dbfs')).to_have_text(re.compile(r'^-?\d+\.\d dBFS$'))
                stage = 'show the temporary transcript'
                expect(page.locator('#room-transcript-label')).to_have_text('临时转写', timeout=15000)
                expect(page.locator('#room-transcript')).not_to_have_text('')
                stage = 'show the completed transcript'
                expect(page.locator('#room-transcription').filter(has_text='最近转写')).to_be_visible(timeout=15000)
                transcript = page.locator('#room-transcript').inner_text()
                assert transcript and transcript == voice.capture['last_text']
                assert voice.capture['frames'] > 0 and voice.capture['peak_dbfs'] > -60
                page.screenshot(path=output / 'room-replay.png', animations='disabled')
                stage = 'clear the transcript after stopping'
                page.locator('#room-voice-action').click()
                expect(page.locator('#room-transcript')).to_have_text('')
                expect(page.locator('#room-mic-level')).to_be_hidden()
                assert voice.stop_event.is_set()
                browser.close()
            assert not app.state.memory.sessions()
        except Exception as error:
            observed = {key: voice.capture.get(key) for key in ('frames', 'level_dbfs', 'peak_dbfs')}
            observed['partial_chars'] = len(voice.capture.get('partial', ''))
            observed['final_chars'] = len(voice.capture.get('last_text', ''))
            label = f'{stage} failed ({type(error).__name__}). Phase {voice.phase}. Capture {observed}. '
            label += ' '.join(str(error).split())[:1000]
            print('::error title=Room replay failed::' + label.replace('%', '%25'), flush=True)
            raise
        finally:
            voice.stop()
            if voice.thread:
                voice.thread.join(3)
            server.should_exit = True
            thread.join(5)
    result = {
        'scope': 'one public sherpa-onnx vendor WAV through the desktop Vosk listener and room UI; hardware replaced with paced PCM',
        'recording_sha256': hashlib.sha256(recording.read_bytes()).hexdigest(),
        'sample_rate': voice.device['sample_rate'],
        'channels': voice.device['channels'],
        'frames_processed': voice.capture['frames'],
        'peak_dbfs': round(voice.capture['peak_dbfs'], 1),
        'partial_shown': True,
        'final_shown': True,
        'cleared_on_stop': True,
        'chat_sessions_created': 0,
    }
    (output / 'room-replay.json').write_text(json.dumps(result, indent=2) + '\n')
    print('::notice title=Room WAV playback::' + json.dumps(result, separators=(',', ':')))


if __name__ == '__main__':
    verify(*(Path(value) for value in sys.argv[1:]))
