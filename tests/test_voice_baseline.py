import hashlib
import zipfile

import pytest

from tools import prepare_local_speech as speech


def test_only_verified_voice_files_are_reused(tmp_path, monkeypatch):
    package = tmp_path / 'package.zip'
    archive = tmp_path / 'artifact.zip'
    output = tmp_path / 'voice'
    with zipfile.ZipFile(package, 'w') as inner:
        inner.writestr('Xiayuluo/_internal/assistant/local-voice-model/voices.bin', b'fixture')
        inner.writestr('Xiayuluo/_internal/assistant/local-voice-model/unknown.bin', b'exclude')
        inner.writestr('Xiayuluo/Xiayuluo.exe', b'exclude')
    with zipfile.ZipFile(archive, 'w') as outer:
        outer.write(package, 'Xiayuluo-Windows.zip')
    with pytest.raises(ValueError, match='artifact'):
        speech.reuse_baseline(archive, output)
    assert not output.exists()
    monkeypatch.setattr(speech, 'BASELINE_DIGEST', speech.digest(archive))
    fixture = {'archive': 'fixture', 'files': {'voices.bin': hashlib.sha256(b'wrong').hexdigest()}}
    monkeypatch.setattr(speech, 'SOURCE', fixture)
    with pytest.raises(ValueError, match='resource'):
        speech.reuse_baseline(archive, output)
    assert not output.exists()
    fixture['files']['voices.bin'] = hashlib.sha256(b'fixture').hexdigest()
    speech.reuse_baseline(archive, output)
    assert list(output.iterdir()) == [output / 'voices.bin']
    assert (output / 'voices.bin').read_bytes() == b'fixture'
    (output / 'voices.bin').write_bytes(b'preserve')
    with pytest.raises(ValueError, match='resource'):
        speech.reuse_baseline(archive, output)
    assert (output / 'voices.bin').read_bytes() == b'preserve'
