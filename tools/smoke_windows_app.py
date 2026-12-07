"""Start the actual packaged backend in isolated storage, without chat or devices."""
from hashlib import sha256
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

import httpx


PET_FILES = (
    'index.js', 'renderer.js', 'region.js', 'live2dcubismcore.min.js', 'cubism-framework.js',
    'mao.webp', 'mao.ico', 'mao/Mao.moc3', 'mao/Mao.pose3.json', 'mao/texture_00.png',
    'mao/motions/mtn_01.motion3.json', 'mao/motions/mtn_02.motion3.json',
    'mao/motions/mtn_03.motion3.json', 'mao/motions/mtn_04.motion3.json',
    'mao/motions/sample_01.motion3.json', 'mao/motions/special_01.motion3.json',
    'mao/motions/special_02.motion3.json', 'mao/motions/special_03.motion3.json',
    'LIVE2D-LICENSES.txt', 'CUBISM-FRAMEWORK-LICENSE.md',
)


def reserve_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def isolated_environment(directory, port, *, data_dir=None, training_dir=None):
    environment = {name: value for name, value in os.environ.items()
                   if not name.endswith(('API_KEY', 'MODEL_KEY'))}
    environment.update(ASSISTANT_DATA_DIR=str(data_dir or directory / 'memory'), ASSISTANT_PORT=str(port),
        ASSISTANT_TRAINING_DIR=str(training_dir or directory / 'training'),
        CLOUD_SYNC_URL='', CLOUD_SYNC_DEVICE_TOKEN='',
        MOBILE_ENABLED='false', DESKTOP_ENABLED='false', VOICE_AUTOSTART='false',
        APPROVAL_MODE='manual', CHAT_PROVIDER='codex', CODEX_WORKSPACE='',
        CODEX_EXECUTABLE=str(directory / 'disabled-codex'),
        OPENAI_BASE_URL='https://api.openai.com/v1', OPENAI_MODEL='gpt-4.1-mini')
    environment.pop('XIAYULUO_UPDATE_HEALTH', None)
    return environment


def stop_child(process):
    # Popen owns this exact child. Never kill another app by name or port.
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def smoke(command, expected_version, *, timeout=30, data_dir=None, training_dir=None, check=None, check_pet_files=True):
    if not command or isinstance(command, (str, bytes)):
        raise ValueError("Smoke command must be an argument list.")
    with TemporaryDirectory(prefix="xiayuluo-packaged-smoke-") as temporary:
        directory = Path(temporary)
        port = reserve_port()
        environment = isolated_environment(directory, port, data_dir=data_dir, training_dir=training_dir)
        environment['ASSISTANT_PACKAGED_SMOKE'] = '1'
        process = subprocess.Popen([*command, "--serve"], cwd=directory, env=environment,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + timeout
            base = f"http://127.0.0.1:{port}"
            with httpx.Client(trust_env=False, timeout=.5) as client:
                while time.monotonic() < deadline:
                    code = process.poll()
                    report = directory / "packaged-smoke-error.txt"
                    if report.is_symlink():
                        raise RuntimeError("Packaged backend diagnostic report is not a regular file.")
                    if report.is_file():
                        # Read only a bounded tail from our isolated diagnostic,
                        # not arbitrary log locations or process environment.
                        with report.open("rb") as stream:
                            stream.seek(0, 2)
                            stream.seek(max(0, stream.tell() - 3000))
                            diagnostic = stream.read(3000).decode("utf-8", errors="replace")
                        if diagnostic:
                            raise RuntimeError("Packaged backend startup failed:\n" + diagnostic)
                    if code is not None:
                        raise RuntimeError(f"Packaged backend exited before readiness (code {code}).")
                    try:
                        root = client.get(base + "/")
                        root.raise_for_status()
                        response = client.get(base + "/api/bootstrap")
                        response.raise_for_status()
                        bootstrap = response.json()
                    except (httpx.HTTPError, ValueError):
                        time.sleep(.05)
                        continue
                    status = bootstrap.get("status", {})
                    runtime = status.get("runtime", {})
                    if "夏鱼洛" not in root.text or runtime.get("version") != expected_version:
                        raise RuntimeError("Packaged backend resources or version do not match the build.")
                    result = {"version": expected_version, "voice_running": False, "api_configured": False}
                    for filename, key in [('xiayuluo-room.webp', 'room_artwork_sha256'),
                                          ('xiayuluo-kitten.webp', 'room_kitten_sha256')]:
                        if filename not in root.text:
                            continue
                        artwork = client.get(f'{base}/static/{filename}').raise_for_status().content
                        if artwork[:4] != b'RIFF' or artwork[8:12] != b'WEBP':
                            raise RuntimeError(f'Packaged artwork is missing or invalid: {filename}.')
                        result[key] = sha256(artwork).hexdigest()
                    if check_pet_files and '/static/pet/index.js' in root.text:
                        hashes = {}
                        for filename in PET_FILES:
                            asset = client.get(f'{base}/static/pet/{filename}').raise_for_status()
                            hashes[filename] = sha256(asset.content).hexdigest()
                            if filename == 'mao/Mao.moc3' and not asset.content.startswith(b'MOC3'):
                                raise RuntimeError('Packaged Mao Live2D model is invalid.')
                        if "'wasm-unsafe-eval'" in root.headers['Content-Security-Policy']:
                            raise RuntimeError('The room page must keep its original script policy.')
                        result['desktop_pet_assets_sha256'] = hashes
                    if (runtime.get("presentation") != "service" or status.get("mobile", {}).get("enabled") is not False
                            or status.get("desktop", {}).get("available") is not False
                            or status.get("model", {}).get("api_configured") is not False
                            or status.get("model", {}).get("codex_connection", {}).get("checked_at") is not None):
                        raise RuntimeError("Packaged backend smoke isolation checks failed.")
                    token = bootstrap.get("token")
                    if not isinstance(token, str) or len(token) < 20:
                        raise RuntimeError("Packaged backend bootstrap is incomplete.")
                    headers = {"X-Assistant-Token": token}
                    voice = client.get(base + "/api/voice", headers=headers)
                    voice.raise_for_status()
                    if voice.json().get("running") is not False:
                        raise RuntimeError("Packaged backend unexpectedly started voice listening.")
                    if process.poll() is not None:
                        raise RuntimeError("Packaged backend stopped during readiness checks.")
                    if check is not None:
                        check(client, base, headers)
                    return result
            raise RuntimeError("Packaged backend did not become ready within the smoke timeout.")
        finally:
            stop_child(process)
