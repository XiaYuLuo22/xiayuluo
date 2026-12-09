from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv.main import DotEnv

from .azure_speech import AzureSpeechConfig


@dataclass(frozen=True)
class Settings:
    api_key: str = ""
    api_base: str = "https://api.openai.com/v1"
    model: str = "gpt-4.1-mini"
    codex_workspace: str = ""
    codex_executable: str = "codex"
    codex_sandbox: str = "read-only"
    desktop_enabled: bool = False
    port: int = 8765
    data_dir: str = ".assistant"
    mobile_enabled: bool = False
    chat_provider: str = "auto"
    approval_mode: str = "auto"
    voice_autostart: bool = True
    training_dir: str = ''
    cloud_sync_url: str = ''
    cloud_sync_device_token: str = ''
    azure_speech: AzureSpeechConfig = field(default_factory=AzureSpeechConfig, repr=False)

    def chat_source(self, preference=None):
        selection = self.chat_provider if preference in (None, 'auto') else preference
        return 'api' if selection == 'api' else 'codex'

    @classmethod
    def load(cls, env_file=None):
        # Only read the selected project's .env, never search parent directories.
        path = Path(env_file) if env_file is not None else Path.cwd() / '.env'
        disabled = os.getenv('PYTHON_DOTENV_DISABLED', '').lower() in {'1', 'true', 't', 'yes', 'y', 'on'}
        values = {} if disabled else DotEnv(path, encoding='utf-8', override=False).dict()
        for name, value in values.items():
            # Keep this credential out of child processes started by the app.
            if value is not None and name not in {'AZURE_SPEECH_KEY', 'AZURE_SPEECH_REGION'}:
                os.environ.setdefault(name, value)
        settings = cls(
            api_key=os.getenv("ASSISTANT_MODEL_KEY") or os.getenv("OPENAI_API_KEY", ""),
            api_base=os.getenv("OPENAI_BASE_URL", cls.api_base).rstrip("/"),
            model=os.getenv("OPENAI_MODEL", cls.model),
            codex_workspace=os.getenv("CODEX_WORKSPACE", ""),
            codex_executable=os.getenv("CODEX_EXECUTABLE", "codex"),
            codex_sandbox=os.getenv("CODEX_SANDBOX", "read-only"),
            desktop_enabled=os.getenv("DESKTOP_ENABLED", "false").lower() == "true",
            port=int(os.getenv("ASSISTANT_PORT", "8765")),
            data_dir=os.getenv("ASSISTANT_DATA_DIR", ".assistant"),
            mobile_enabled=os.getenv("MOBILE_ENABLED", "false").lower() == "true",
            chat_provider=os.getenv("CHAT_PROVIDER", "auto").strip().lower(),
            approval_mode=os.getenv("APPROVAL_MODE", "auto").strip().lower(),
            voice_autostart=os.getenv("VOICE_AUTOSTART", "true").strip().lower() == "true",
            training_dir=os.getenv('ASSISTANT_TRAINING_DIR', '').strip(),
            cloud_sync_url=os.getenv('CLOUD_SYNC_URL', '').strip(),
            cloud_sync_device_token=os.getenv('CLOUD_SYNC_DEVICE_TOKEN', '').strip(),
            azure_speech=AzureSpeechConfig(
                region=(values.get('AZURE_SPEECH_REGION') or '').strip().lower(),
                key=(values.get('AZURE_SPEECH_KEY') or '').strip(),
            ),
        )
        url = urlsplit(settings.api_base)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username:
            raise ValueError("OPENAI_BASE_URL 必须是 HTTP(S) 服务地址，不能包含凭据。")
        if url.scheme == "http" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("远程模型接口必须使用 HTTPS。")
        if settings.codex_sandbox not in {"read-only", "workspace-write"}:
            raise ValueError("CODEX_SANDBOX 只能为 read-only 或 workspace-write。")
        if settings.chat_provider not in {"auto", "api", "codex"}:
            raise ValueError("CHAT_PROVIDER 只能为 auto、api 或 codex。")
        if settings.approval_mode not in {"auto", "manual"}:
            raise ValueError("APPROVAL_MODE 只能为 auto 或 manual。")
        if not 1024 <= settings.port <= 65535:
            raise ValueError("ASSISTANT_PORT 必须在 1024–65535 之间。")
        if settings.training_dir and not Path(settings.training_dir).is_absolute():
            raise ValueError('ASSISTANT_TRAINING_DIR 必须是绝对路径，训练数据不能依赖安装目录。')
        if bool(settings.cloud_sync_url) != bool(settings.cloud_sync_device_token):
            raise ValueError('云同步需同时配置 CLOUD_SYNC_URL 和设备专用 CLOUD_SYNC_DEVICE_TOKEN；不要使用管理员密钥。')
        if settings.cloud_sync_url:
            cloud = urlsplit(settings.cloud_sync_url)
            if (cloud.scheme != 'https' or not cloud.hostname or cloud.username or cloud.password
                    or cloud.query or cloud.fragment or cloud.path not in ('', '/')):
                raise ValueError('CLOUD_SYNC_URL 必须是不含凭据、查询参数或子路径的 HTTPS 服务根地址。')
        return settings
