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


class VoiceReplyError(ValueError):
    pass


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
        self.input_error = ''
        self.diagnostic = False
        self.capture = {}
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
            self.input_id = json.loads(self.input_path.read_text(encoding='utf-8'))['device']
            if self.input_id is not None and (not isinstance(self.input_id, str)
                                              or not re.fullmatch(r'[a-f0-9]{24}', self.input_id)):
                raise ValueError('invalid device')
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
        return {'selected': self.input_id, 'warning': self.input_error, 'devices': [
            {**device.public(), 'default': device.index == default, 'selectable': counts[device.id] == 1}
            for device in devices]}

    def select_input(self, device_id):
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError('请先停止监听，再更换麦克风。')
            if device_id is not None and not any(device['id'] == device_id and device['selectable']
                                                 for device in self.inputs()['devices']):
                raise ValueError('该麦克风不存在或名称重复，请刷新列表后重新选择。')
            if self.input_path is not None:
                temporary = None
                try:
                    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.input_path.parent,
                                            prefix='.voice-input-', delete=False) as output:
                        temporary = Path(output.name)
                        json.dump({'device': device_id}, output)
                    temporary.replace(self.input_path)
                except OSError as error:
                    raise ValueError('无法保存麦克风设置。') from error
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
            self.input_id = device_id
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

    def _speak(self, text):
        if self.speech is None or self.stop_event.is_set():
            return
        try:
            ticket = self.speech.say(text, source='voice')
        except ValueError:
            return  # A muted/unavailable speaker never silently opens another TTS path.
        while not ticket.done.wait(.03):
            if self.stop_event.is_set():
                self.speech.stop(source='voice')
                return

    def available(self):
        if self.platform != "win32":
            return False, "仅 Windows 桌面 App 支持本机语音；网页/云端不监听麦克风。"
        if not all(importlib.util.find_spec(name) for name in ('vosk', 'sounddevice', 'numpy', 'soxr', 'webrtcvad')):
            return False, '缺少语音依赖，请安装 .[app,desktop,voice] 或使用含语音的新版安装包。'
        if not (self.model / "am/final.mdl").is_file():
            return False, "缺少官方离线中文模型，请先运行 tools/prepare_voice_model.py。"
        return True, "开启后无需唤醒词；本地完整识别的文字将发送至 Codex 只读问答，旁人的话也可能被识别。"

    def status(self):
        available, reason = self.available()
        return {"available": available, "reason": reason, "running": bool(self.thread and self.thread.is_alive()),
                "phase": self.phase, "message": self.message, "session_id": self.session,
                "mode": "conversation", "wake_word": None, "follow_up_seconds": None,
                "autostart": self.autostart, "autostart_attempted": self.autostart_attempted,
                "diagnostic": self.diagnostic, "engine": self.engine, "engine_note": self.engine_note,
                "capture": dict(self.capture)}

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
            if self.speech is not None:
                self.speech.block_background(True)
            self.phase, self.message = "starting", "正在加载离线模型和麦克风…"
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

    def _request(self, client, path, body=None):
        response = client.request("GET" if body is None else "POST", self.url + "/api/" + path, json=body)
        if response.status_code >= 400:
            raise ValueError("对话请求失败，请检查电脑聊天配置后重试；不会自动重发。")
        return response.json()

    def _chat(self, client, prompt):
        if not self.session:
            self.session = self._request(client, "sessions", {})["id"]
        text, done, pending = [], False, False
        with client.stream("POST", self.url + "/api/chat",
                           json={"session_id": self.session, "message": prompt, "mode": "chat",
                                 **({"voice_token": self.voice_token} if self.voice_token else {})}) as response:
            if response.status_code != 200:
                raise ValueError("对话请求失败；请查看聊天配置，不会自动重发。")
            self.connection = response
            for line in response.iter_lines():
                if self.stop_event.is_set():
                    return ""
                if len(line) > 65536:
                    raise ValueError("回复事件过大，已停止。")
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:].strip())
                if event.get("type") == "error":
                    from .tools import CodexFailure
                    message = CodexFailure.MESSAGES.get(event.get('code'), '本轮回复失败；请在聊天页查看详情。')
                    raise VoiceReplyError(message)
                if event.get("type") == "text":
                    text.append(event.get("text", ""))
                    if sum(map(len, text)) > 100000:
                        raise ValueError("回复过长，已停止。")
                if event.get("type") == "action":
                    pending = True
                if event.get("type") == "done":
                    done = True
            self.connection = None
        if not done:
            raise ValueError("对话连接中断，不会自动重发。")
        if pending:
            # Approval and tool execution remain in the desktop interface.
            self.phase, self.message = "approval", "请到电脑待确认任务批准，本轮不会自动执行。"
            return "本轮需要你在电脑待确认任务中批准。批准后的回答请查看聊天记录。"
        return "".join(text) or "本轮没有可朗读的回复。"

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

    def _listen(self, samples, overflow, stream, device, phrase, client):
        from .voice_audio import MicrophoneError, PcmFrames, SILENCE_DBFS, level_dbfs

        pcm = PcmFrames(device['sample_rate'], device['channels'], device['dtype'])
        self.capture = {'device': device, 'frames': 0, 'level_dbfs': None, 'peak_dbfs': None,
                        'partial': '', 'last_text': '', 'utterance_active': False, 'discontinuities': 0}
        gate = ConversationGate()
        generation = self.speech_generation
        last_input = time.monotonic()
        listening = ('正在检测本机麦克风；转写仅在此处显示。' if client is None else
                     '可以直接说话，无需唤醒词；说“停止监听”可关闭麦克风。')

        def reset_audio():
            self._clear_audio(samples)
            pcm.reset()
            phrase.reset()
            self.capture.update(level_dbfs=None, partial='', utterance_active=False)

        self.phase, self.message = 'listening', listening
        while not self.stop_event.is_set():
            if self._pause_for_playback(stream, samples, reset_audio):
                generation = self.speech_generation
                last_input = time.monotonic()
                self.message = listening
                continue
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
                dbfs = level_dbfs(frame)
                old_level = self.capture['level_dbfs']
                peak = self.capture['peak_dbfs']
                self.capture.update(frames=self.capture['frames'] + 1,
                                    level_dbfs=max(dbfs, (old_level if old_level is not None else SILENCE_DBFS) - 3),
                                    peak_dbfs=max(dbfs, peak if peak is not None else SILENCE_DBFS))
                transcript = phrase.feed(frame)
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
                self.phase, self.message = 'thinking', '正在进行只读语音问答；回答时暂停识别。'
                reply = self._chat(client, prompt)
                if self.stop_event.is_set():
                    break
                self.phase, self.message = 'speaking', '正在朗读，暂停识别以避免回声。'
                self._speak(reply)
                reset_audio()
                generation = self.speech_generation
                self._resume_input(stream)
                last_input = time.monotonic()
                self.phase, self.message = 'listening', listening
                break  # Remaining frames predate the answer and can't begin another turn.

    def _run(self):
        stream = None
        failure = '无法加载离线中文识别器，请检查安装包或本地模型。'
        reported_errors = (VoiceReplyError,)
        try:
            import sounddevice as sd
            import vosk
            from .voice_audio import ASR_RATE, MicrophoneError, VoskPhrase, open_input, sensevoice_decoder

            reported_errors = (VoiceReplyError, MicrophoneError)
            vosk.SetLogLevel(-1)
            model = vosk.Model(str(self.model))
            final_decoder = None
            self.engine, self.engine_note = 'vosk', ''
            if (self.sensevoice / 'model.int8.onnx').is_file():
                try:
                    final_decoder = sensevoice_decoder(self.sensevoice)
                except (ImportError, OSError, RuntimeError, ValueError):
                    self.engine_note = 'SenseVoice 加载失败，当前使用 Vosk。'
                else:
                    self.engine = 'sensevoice'
            phrase = VoskPhrase(vosk.KaldiRecognizer(model, ASR_RATE), final_decoder=final_decoder)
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
            stream, device = open_input(sd, self.input_id, receive)
            with self.lock:
                if self.stop_event.is_set():
                    return
                self.microphone = stream
            context = (nullcontext() if self.diagnostic else httpx.Client(headers={'X-Assistant-Token': self.token},
                       trust_env=False, timeout=httpx.Timeout(100, connect=5)))
            with context as client:
                if client is not None and not self.stop_event.is_set():
                    failure = '语音问答授权失败，请重新打开 App 后重试。'
                    lease = self._request(client, 'voice/sessions', {'confirm': True})
                    self.session, self.voice_token = lease['session_id'], lease['voice_token']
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
