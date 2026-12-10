"""Authorized offline microphone recognition, independent of the desktop renderer.

While visibly enabled, completed utterances reach the read-only chat API without
a wake word. No audio is saved/uploaded. Stop closes the microphone until a new
explicit start (or the next application launch).
Tool/Codex approvals are deliberately not implemented here.
"""
import importlib.util
import json
from contextlib import nullcontext
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
import time

import httpx


WAKE_NAMES = ("夏鱼洛", "夏雨洛", "夏雨落", "下雨落")
STOP_WORDS = {"停止对话", "结束对话", "退出语音", "停止监听"}
VOICE_ENDPOINT_MS = 1800
VOICE_ENDPOINT_OPTIONS = (1200, VOICE_ENDPOINT_MS, 3000)
MIC_LEVELS = {'sensitive': -52, 'headset': -42, 'strict': -34}


class VoiceReplyError(ValueError):
    def __init__(self, message, *, recoverable=False):
        super().__init__(message)
        self.recoverable = recoverable


class WakeGate:
    """Legacy wake-word gate, retained for compatibility, not used by the service."""
    def __init__(self, clock=time.monotonic):
        self.clock, self.until = clock, 0.0

    def feed(self, text):
        text = re.sub(r"\s+", "", text)[:2000]
        wake = next(((text.find(name), name) for name in WAKE_NAMES if name in text), None)
        if wake:
            text = text[wake[0] + len(wake[1]):].strip("，。！？,.!?、")
            self.until = self.clock() + 30
        elif self.clock() >= self.until:
            return "ignore", ""
        if text.strip("，。！？,.!?、") in STOP_WORDS:
            self.until = 0
            return ("stop" if text.strip("，。！？,.!?、") in {"退出语音", "停止监听"} else "sleep"), ""
        if not text:
            return ("wake", "") if wake else ("ignore", "")
        self.until = self.clock() + 30
        return "chat", text

    def resume(self):
        self.until = self.clock() + 30


class ConversationGate:
    """No-wake mode for a visibly enabled microphone; final transcripts only.

    This is not speaker authentication: nearby speech can be recognized too.
    Stop commands close this gate permanently, rather than silently returning to
    wake-word listening or restarting after an answer.
    """
    def __init__(self):
        self.stopped = False

    def feed(self, text):
        if self.stopped:
            return "ignore", ""
        text = re.sub(r"\s+", " ", text).strip()[:2000].strip("，。！？,.!?、 ")
        if not text:
            return "ignore", ""
        command = re.sub(r"\s+", "", text)
        for name in WAKE_NAMES:
            if command.startswith(name):
                command = command[len(name):].strip("，。！？,.!?、")
                break
        if command in STOP_WORDS:
            self.stopped = True
            return "stop", ""
        return "chat", text


def model_directory():
    return Path(__file__).resolve().parent / "voice-model"


class DesktopVoice:
    def __init__(self, url, token, *, platform=None, model=None, autostart=True, speech=None, data_dir=None):
        self.url, self.token = url, token
        self.platform = platform or sys.platform
        self.model = Path(model) if model else model_directory()
        self.sensevoice = self.model.parent / 'sensevoice-model'
        self.engine = 'vosk'
        self.engine_note = ''
        self.stop_event, self.lock = Event(), Lock()
        self.thread = None
        self.session = None
        self.phase, self.message = "off", "语音未开启。"
        self.connection = None
        self.voice_token = None
        self.microphone = None
        self.input_path = Path(data_dir) / 'voice-input.json' if data_dir is not None else None
        self.input_id = None
        self.sensitivity = 'headset'
        self.endpoint_ms = VOICE_ENDPOINT_MS
        self.input_error = ''
        self.diagnostic = False
        self.capture = {}
        self.startup_timing = {}
        self._start_requested = None
        self._vosk_model = None
        self._sensevoice_thread = None
        self._sensevoice_result = None
        self.reply_timing = {}
        self.reply_audio = ''
        self.reply_audio_error = False
        self.reply_error = ''
        self._load_input()
        self.autostart = autostart
        self.autostart_attempted = False
        self.speech = speech
        self.speech_active = Event()
        self.speech_generation = 0
        if speech is not None:
            speech.set_activity_callback(self._speech_activity)

    def _speech_activity(self, active):
        if active:
            self.speech_generation += 1
            self.speech_active.set()
        else:
            self.speech_active.clear()

    def _load_input(self):
        if self.input_path is None or not self.input_path.exists():
            return
        try:
            if self.input_path.stat().st_size > 1024:
                raise ValueError('oversize')
            config = json.loads(self.input_path.read_text(encoding='utf-8'))
            device = config['device']
            if device is not None and (not isinstance(device, str) or not re.fullmatch(r'[a-f0-9]{24}', device)):
                raise ValueError('invalid device')
            sensitivity = config.get('sensitivity', 'headset')
            if sensitivity not in MIC_LEVELS:
                raise ValueError('invalid sensitivity')
            endpoint = config.get('endpoint_ms', VOICE_ENDPOINT_MS)
            if type(endpoint) is not int or endpoint not in VOICE_ENDPOINT_OPTIONS:
                raise ValueError('invalid endpoint')
            self.input_id, self.sensitivity, self.endpoint_ms = device, sensitivity, endpoint
        except (OSError, ValueError, KeyError, TypeError):
            self.input_id = None
            self.input_error = '麦克风设置无法读取，请重新选择输入设备。'

    def inputs(self):
        if self.platform != 'win32' or not importlib.util.find_spec('sounddevice'):
            raise ValueError('此电脑未安装 Windows 麦克风支持。')
        import sounddevice as sd
        from .voice_audio import input_devices
        devices, default = input_devices(sd)
        counts = {}
        for device in devices:
            counts[device.id] = counts.get(device.id, 0) + 1
        return {'selected': self.input_id, 'sensitivity': self.sensitivity, 'endpoint_ms': self.endpoint_ms,
                'warning': self.input_error, 'devices': [
            {**device.public(), 'default': device.index == default, 'selectable': counts[device.id] == 1}
            for device in devices]}

    def select_input(self, device_id, *, sensitivity=None, endpoint_ms=None):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError('请先停止监听，再调整麦克风。')
            sensitivity = self.sensitivity if sensitivity is None else sensitivity
            if sensitivity not in MIC_LEVELS:
                raise ValueError('收音灵敏度无效。')
            endpoint_ms = self.endpoint_ms if endpoint_ms is None else endpoint_ms
            if type(endpoint_ms) is not int or endpoint_ms not in VOICE_ENDPOINT_OPTIONS:
                raise ValueError('请选择可用的说完等待时间。')
            if device_id is not None and not any(device['id'] == device_id and device['selectable']
                                                 for device in self.inputs()['devices']):
                raise ValueError('该麦克风不存在或名称重复，请刷新列表后重新选择。')
            if self.input_path is not None:
                temporary = None
                try:
                    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.input_path.parent,
                                            prefix='.voice-input-', delete=False) as output:
                        temporary = Path(output.name)
                        json.dump({'device': device_id, 'sensitivity': sensitivity, 'endpoint_ms': endpoint_ms}, output)
                    temporary.replace(self.input_path)
                except OSError as error:
                    raise ValueError('无法保存麦克风设置。') from error
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
            self.input_id = device_id
            self.sensitivity = sensitivity
            self.endpoint_ms = endpoint_ms
            self.input_error = ''
            return {'selected': self.input_id}

    @staticmethod
    def _clear_audio(samples):
        while True:
            try:
                samples.get_nowait()
            except Empty:
                return

    def _resume_input(self, stream):
        with self.lock:
            if self.stop_event.is_set():
                return False
            stream.start()
            return True

    def _pause_for_playback(self, stream, samples, reset):
        """Only the ASR worker stops/restarts its native stream, never the UI/TTS thread."""
        if not self.speech_active.is_set():
            return False
        stream.stop()
        self._clear_audio(samples)
        reset()
        self.phase, self.message = "speaking", "正在朗读回复，暂停麦克风识别以避免回声。"
        while self.speech_active.is_set() and not self.stop_event.wait(.03):
            pass
        self._clear_audio(samples)
        reset()
        if self._resume_input(stream):
            self.phase, self.message = "listening", "可以直接说话，无需唤醒词；完整识别文字将用于只读问答。"
        return True

    def _speak(self, text, *, generation=None):
        if self.stop_event.is_set():
            return
        if self.speech is None:
            self.reply_audio = '文字已回复。本机朗读尚未就绪。'
            self.reply_audio_error = True
            return
        try:
            options = {'expected_generation': generation} if generation is not None else {}
            ticket = self.speech.say(text, source='voice', **options)
        except ValueError as error:
            self.reply_audio = '文字已回复。' + str(error)
            self.reply_audio_error = True
            return
        self.phase, self.message = 'speaking', '正在朗读，暂停识别以避免回声。'
        while not ticket.done.wait(.03):
            if self.stop_event.is_set():
                self.speech.stop(source='voice')
                return
        self.reply_audio_error = bool(ticket.error)
        self.reply_audio = ('文字已回复。' + ticket.error if ticket.error else
                            '朗读已停止。' if ticket.cancelled else '已朗读回复。')

    def available(self):
        if self.platform != "win32":
            return False, "仅 Windows 桌面 App 支持本机语音；网页/云端不监听麦克风。"
        if not all(importlib.util.find_spec(name) for name in ('vosk', 'sounddevice', 'numpy', 'soxr', 'webrtcvad')):
            return False, '缺少语音依赖，请安装 .[app,desktop,voice] 或使用含语音的新版安装包。'
        if not (self.model / "am/final.mdl").is_file():
            return False, "缺少官方离线中文模型，请先运行 tools/prepare_voice_model.py。"
        return True, "已满足本机语音条件。通过收音门槛的完整转写会自动发给 Codex。"

    def status(self):
        available, reason = self.available()
        return {"available": available, "reason": reason, "running": bool(self.thread and self.thread.is_alive()),
                "phase": self.phase, "message": self.message, "session_id": self.session,
                "mode": "conversation", "wake_word": None, "follow_up_seconds": None,
                "autostart": self.autostart, "autostart_attempted": self.autostart_attempted,
                "diagnostic": self.diagnostic, "engine": self.engine, "engine_note": self.engine_note,
                "capture": dict(self.capture), "min_level_dbfs": MIC_LEVELS[self.sensitivity],
                "endpoint_ms": self.endpoint_ms, "startup_timing": dict(self.startup_timing),
                "reply_timing": dict(self.reply_timing), "reply_audio": self.reply_audio,
                "reply_audio_error": self.reply_audio_error, "reply_error": self.reply_error}

    def app_opened(self):
        """Called by the native window, never by headless service/UI polling."""
        if self.platform != "win32":
            return self.status()
        try:
            return self.start(automatic=True)
        except ValueError as error:
            self.phase, self.message = "off", "自动语音未开启：" + str(error)
            return self.status()

    def start(self, *, automatic=False, diagnostic=False):
        with self.lock:
            if automatic and (not self.autostart or self.autostart_attempted):
                return self.status()
            self.autostart_attempted = True
            if self.thread and self.thread.is_alive():
                if not automatic and diagnostic != self.diagnostic:
                    raise ValueError('请先停止当前监听，再切换麦克风检测或语音对话。')
                return self.status()
            ready, reason = self.available()
            if not ready:
                raise ValueError(reason)
            if self.input_error:
                raise ValueError(self.input_error)
            self.stop_event = Event()
            self.diagnostic = diagnostic
            self.capture = {}
            self.startup_timing = {}
            self._start_requested = time.monotonic()
            self.reply_timing = {}
            self.reply_audio = ''
            self.reply_audio_error = False
            self.reply_error = ''
            if self.speech is not None:
                self.speech.block_background(True)
            self.phase, self.message = "starting", "正在准备本机识别模型…"
            self.thread = Thread(target=self._run, name="xiayuluo-offline-voice", daemon=True)
            self.thread.start()
        return self.status()

    def stop(self):
        with self.lock:
            self.autostart_attempted = True  # Stop wins over a delayed/repeated window-shown event.
            self.stop_event.set()
        if self.speech is not None:
            self.speech.stop(source='voice')
        if self.microphone:
            try:
                self.microphone.abort()
            except Exception:
                pass
        connection = self.connection
        if connection:
            connection.close()
        self.phase, self.message = "off", "语音已停止；本次打开不自动重启，重新打开 App 后再尝试待命。"

    @staticmethod
    def _request_error(response, fallback):
        try:
            detail = response.json().get('detail')
        except (ValueError, AttributeError):
            detail = None
        return VoiceReplyError(detail if isinstance(detail, str) and 0 < len(detail) <= 240 else fallback)

    def _request(self, client, path, body=None):
        response = client.request("GET" if body is None else "POST", self.url + "/api/" + path, json=body)
        if response.status_code >= 400:
            raise self._request_error(response, '语音对话请求失败，请检查电脑聊天配置后重试。')
        return response.json()

    def _chat(self, client, prompt):
        if not self.session:
            self.session = self._request(client, "sessions", {})["id"]
        text, done, pending = [], False, False
        started, length = time.monotonic(), 0
        try:
            with client.stream("POST", self.url + "/api/chat",
                               timeout=httpx.Timeout(100, connect=5),
                               json={"session_id": self.session, "message": prompt, "mode": "chat",
                                     **({"voice_token": self.voice_token} if self.voice_token else {})}) as response:
                if response.status_code != 200:
                    response.read()
                    raise self._request_error(response, '语音对话请求失败，请查看聊天配置后重试。')
                self.connection = response
                self.message = '问题已送达，正在等待 Codex 回复。'
                for line in response.iter_lines():
                    if self.stop_event.is_set():
                        return ""
                    if len(line) > 65536:
                        raise VoiceReplyError('回复事件过大，已停止。')
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:].strip())
                    kind = event.get("type")
                    if kind == "error":
                        from .tools import CodexFailure
                        code = event.get('code')
                        message = CodexFailure.MESSAGES.get(code, '本轮回复失败，请在语音对话里查看。')
                        raise VoiceReplyError(message, recoverable=code in {'timeout', 'first_text_timeout', 'login_timeout'})
                    if kind == 'status':
                        stage = (event.get('timing') or {}).get('stage')
                        if stage in {'codex_login', 'codex_turn_started'}:
                            self.reply_timing[stage + '_ms'] = round((time.monotonic() - started) * 1000)
                            self.message = ('已核实 ChatGPT 登录，正在启动 Codex。' if stage == 'codex_login'
                                            else 'Codex 已开始处理，正在等待首段正文。')
                    if kind == "text":
                        part = event.get("text", "")
                        if part.strip() and 'first_text_ms' not in self.reply_timing:
                            self.reply_timing['first_text_ms'] = round((time.monotonic() - started) * 1000)
                            self.message = '已收到回答，稍后朗读完整回复。'
                        text.append(part)
                        length += len(part)
                        if length > 100000:
                            raise VoiceReplyError('回复过长，已停止。')
                    if kind == "action":
                        pending = True
                    if kind == "done":
                        done = True
                        self.reply_timing['complete_ms'] = round((time.monotonic() - started) * 1000)
                        break
        except httpx.TimeoutException as error:
            raise VoiceReplyError('等待 Codex 返回语音回复超时，本句已结束。', recoverable=True) from error
        finally:
            self.connection = None
            if not done:
                self.reply_timing['stopped_ms'] = round((time.monotonic() - started) * 1000)
        if not done:
            raise VoiceReplyError('语音对话连接中断，请重试。')
        if pending:
            # Approval and tool execution remain in the desktop interface.
            self.phase, self.message = "approval", "请到电脑待确认任务批准，本轮不会自动执行。"
            return "本轮需要你在电脑待确认任务中批准。批准后的回答请查看聊天记录。"
        reply = "".join(text).strip()
        if not reply:
            raise VoiceReplyError('本轮没有收到可朗读的正文。')
        return reply

    def _heartbeat(self, halt, lease_token):
        with httpx.Client(headers={'X-Assistant-Token': self.token}, trust_env=False, timeout=5) as pulse:
            while not halt.wait(40):
                try:
                    self._request(pulse, 'voice/heartbeat', {'voice_token': lease_token})
                except Exception:
                    if not halt.is_set():
                        self.stop()
                        self.phase, self.message = 'error', '语音授权连接已中断，监听已停止，请重新开启。'
                    return

    def _start_sensevoice(self, loader):
        if not (self.sensevoice / 'model.int8.onnx').is_file():
            return
        self.engine_note = 'SenseVoice 正在加载，当前使用 Vosk 收音转写。'
        if self._sensevoice_result and self._sensevoice_result[0] is not None:
            return
        if self._sensevoice_thread is not None and self._sensevoice_thread.is_alive():
            return
        self._sensevoice_result = None

        def load():
            try:
                decoder = loader(self.sensevoice)
                self._sensevoice_result = (decoder, time.monotonic())
            except Exception:
                self._sensevoice_result = (None, time.monotonic())

        self._sensevoice_thread = Thread(target=load, name='xiayuluo-sensevoice-loader', daemon=True)
        self._sensevoice_thread.start()

    def _listen(self, samples, overflow, stream, device, phrase, client):
        from .voice_audio import MicrophoneError, PcmFrames, SILENCE_DBFS, level_dbfs

        started = self._start_requested or time.monotonic()
        pcm = PcmFrames(device['sample_rate'], device['channels'], device['dtype'])
        self.capture = {'device': device, 'frames': 0, 'level_dbfs': None, 'peak_dbfs': None,
                        'partial': '', 'last_text': '', 'utterance_active': False, 'discontinuities': 0}
        gate = ConversationGate()
        generation = self.speech_generation
        last_input = time.monotonic()
        listening = ('正在检测本机麦克风；转写仅在此处显示。' if client is None else
                     '可以直接说话，无需唤醒词；说“停止监听”可关闭麦克风。')
        waiting_input = '麦克风已打开，正在等待首帧音频…'
        final_applied = False

        def reset_audio():
            self._clear_audio(samples)
            pcm.reset()
            phrase.reset()
            self.capture.update(level_dbfs=None, partial='', utterance_active=False)

        self.phase, self.message = 'starting', waiting_input
        while not self.stop_event.is_set():
            if self._pause_for_playback(stream, samples, reset_audio):
                generation = self.speech_generation
                last_input = time.monotonic()
                if not self.stop_event.is_set():
                    self.phase, self.message = (('listening', listening) if 'first_audio_ms' in self.startup_timing
                                                else ('starting', waiting_input))
                continue
            result = self._sensevoice_result
            if result is not None and not final_applied and not phrase.duration:
                decoder, loaded_at = result
                final_applied = True
                if decoder is None:
                    self.engine_note = 'SenseVoice 加载失败，当前使用 Vosk。'
                else:
                    phrase.final_decoder = decoder
                    self.engine, self.engine_note = 'sensevoice', ''
                    self.startup_timing['sensevoice_ready_ms'] = max(0, round((loaded_at - started) * 1000))
            if generation != self.speech_generation or overflow.is_set():
                if overflow.is_set():
                    overflow.clear()
                    self.capture['discontinuities'] += 1
                    self.message = '麦克风输入有中断，已丢弃不完整语句；请再说一次。'
                reset_audio()
                generation = self.speech_generation
            try:
                audio = samples.get(timeout=.1)
            except Empty:
                if time.monotonic() - last_input > 3 and not self.stop_event.is_set():
                    raise MicrophoneError(f'已打开「{device["name"]}」，但 3 秒未收到音频，请检查权限、占用或连接。')
                continue
            last_input = time.monotonic()
            for frame in pcm.feed(audio):
                if self.stop_event.is_set() or generation != self.speech_generation or overflow.is_set():
                    break
                if 'first_audio_ms' not in self.startup_timing:
                    self.startup_timing['first_audio_ms'] = round((time.monotonic() - started) * 1000)
                    self.phase, self.message = 'listening', listening
                dbfs = level_dbfs(frame)
                old_level = self.capture['level_dbfs']
                peak = self.capture['peak_dbfs']
                self.capture.update(frames=self.capture['frames'] + 1,
                                    level_dbfs=max(dbfs, (old_level if old_level is not None else SILENCE_DBFS) - 3),
                                    peak_dbfs=max(dbfs, peak if peak is not None else SILENCE_DBFS))
                transcript = phrase.feed(frame, dbfs=dbfs)
                self.capture['partial'] = phrase.partial
                self.capture['utterance_active'] = bool(getattr(phrase, 'duration', 0) or getattr(phrase, 'voiced', 0))
                if transcript is None:
                    continue
                self.capture['last_text'] = transcript
                self.capture['final_engine'] = getattr(phrase, 'last_engine', 'vosk')
                self.message = listening if transcript else '检测到声音，本句没有可用转写。'
                if client is None or self.stop_event.is_set() or generation != self.speech_generation or overflow.is_set():
                    continue
                action, prompt = gate.feed(transcript)
                if action == 'ignore':
                    continue
                stream.stop()
                if action == 'stop':
                    self.stop_event.set()
                    break
                self.capture['level_dbfs'] = None
                self.reply_timing = {}
                self.reply_audio = ''
                self.reply_audio_error = False
                self.reply_error = ''
                generation_at_question = self.speech.status()['generation'] if self.speech is not None else None
                self.phase, self.message = 'thinking', '已完成转写，正在发送这句话。'
                try:
                    reply = self._chat(client, prompt)
                except VoiceReplyError as error:
                    if not error.recoverable:
                        raise
                    self.reply_error = str(error)
                    reply = ''
                if self.stop_event.is_set():
                    break
                if reply:
                    self._speak(reply, generation=generation_at_question)
                reset_audio()
                generation = self.speech_generation
                if not self._resume_input(stream):
                    break
                last_input = time.monotonic()
                self.phase = 'listening'
                self.message = (self.reply_error + ' 当前仍在收音，可以说下一句话。') if self.reply_error else listening
                break  # Remaining frames predate the answer and can't begin another turn.

    def _run(self):
        stream = None
        started = self._start_requested or time.monotonic()
        self._start_requested = started
        failure = '无法加载离线中文识别器，请检查安装包或本地模型。'
        reported_errors = (VoiceReplyError,)
        try:
            import sounddevice as sd
            import vosk
            from .voice_audio import ASR_RATE, MicrophoneError, VoskPhrase, open_input, sensevoice_decoder

            reported_errors = (VoiceReplyError, MicrophoneError)
            cached = self._vosk_model is not None
            if not cached:
                vosk.SetLogLevel(-1)
                self._vosk_model = vosk.Model(str(self.model))
            self.engine, self.engine_note = 'vosk', ''
            phrase = VoskPhrase(vosk.KaldiRecognizer(self._vosk_model, ASR_RATE),
                                min_level=MIC_LEVELS[self.sensitivity], endpoint_ms=self.endpoint_ms)
            self.startup_timing.update(vosk_ready_ms=round((time.monotonic() - started) * 1000), vosk_cached=cached)
            if self.stop_event.is_set():
                return
            samples = Queue(maxsize=64)
            overflow = Event()

            def receive(data, frames, timing, status):
                if self.speech_active.is_set() or self.stop_event.is_set():
                    return
                if status:
                    overflow.set()
                try:
                    samples.put_nowait(bytes(data))
                except Full:
                    overflow.set()

            failure = '无法启动麦克风，请检查权限、占用或连接。'
            self.message = '正在打开所选麦克风…'
            stream, device = open_input(sd, self.input_id, receive)
            self.startup_timing['device_open_ms'] = round((time.monotonic() - started) * 1000)
            with self.lock:
                if self.stop_event.is_set():
                    return
                self.microphone = stream
            self._start_sensevoice(sensevoice_decoder)
            context = (nullcontext() if self.diagnostic else httpx.Client(headers={'X-Assistant-Token': self.token},
                       trust_env=False, timeout=5))
            with context as client:
                if client is not None and not self.stop_event.is_set():
                    failure = '语音问答授权失败，请重新打开 App 后重试。'
                    self.message = '麦克风已打开，正在核实本机语音授权…'
                    lease = self._request(client, 'voice/sessions', {'confirm': True})
                    self.session, self.voice_token = lease['session_id'], lease['voice_token']
                    self.startup_timing['lease_ready_ms'] = round((time.monotonic() - started) * 1000)
                    Thread(target=self._heartbeat, args=(self.stop_event, self.voice_token),
                           name='xiayuluo-voice-lease', daemon=True).start()
                failure = '语音已停止，请检查麦克风和聊天配置。可先单独检测麦克风。'
                self._listen(samples, overflow, stream, device, phrase, client)
        except Exception as error:
            if not self.stop_event.is_set():
                self.phase, self.message = 'error', str(error) if isinstance(error, reported_errors) else failure
        finally:
            self.stop_event.set()
            self.microphone = None
            self.connection = None
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            self.capture.update(level_dbfs=None, partial='', last_text='', utterance_active=False)
            if self.speech is not None:
                self.speech.stop(source='voice')
                self.speech.block_background(False)
            if self.voice_token:
                try:
                    with httpx.Client(headers={"X-Assistant-Token": self.token}, trust_env=False, timeout=3) as revoke:
                        self._request(revoke, "voice/revoke", {"voice_token": self.voice_token})
                except Exception:
                    pass  # Server expires a missing heartbeat in 150 seconds.
                self.voice_token = None
            if self.phase != "error":
                self.phase, self.message = "off", "语音已停止。"
