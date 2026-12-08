"""Prepare the pinned SenseVoice weights for the Windows installer."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory

import httpx

from tools.prepare_voice_model import ROOT


SENSEVOICE_DIR = ROOT / 'assistant/sensevoice-model'
SOURCE = json.loads((ROOT / 'tools/voice-sources.json').read_text(encoding='utf-8'))['sensevoice']


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def verify_resources(directory, source, *, notice=None):
    for name, expected in source['files'].items():
        path = directory / name
        if not path.is_file() or path.is_symlink() or digest(path) != expected:
            raise ValueError(f'{source["archive"]} resource missing or different from the official file: {name}')
    if notice is not None and not (directory / 'LICENSE.txt').is_file():
        raise ValueError(f'{source["archive"]} attribution or license is missing.')


def prepare_resources(destination, source, archive=None, *, notice=None):
    if destination.exists():
        verify_resources(destination, source, notice=notice)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='xiayuluo-voice-assets-', dir=destination.parent) as name:
        temporary = Path(name)
        if archive is None:
            archive = temporary / 'model.tar.bz2'
            with httpx.stream('GET', source['url'], follow_redirects=True, timeout=90) as response:
                response.raise_for_status()
                size = 0
                with archive.open('xb') as output:
                    for chunk in response.iter_bytes(65536):
                        size += len(chunk)
                        if size > 170_000_000:
                            raise ValueError('Voice-model download exceeds its fixed size limit.')
                        output.write(chunk)
        if digest(archive) != source['sha256']:
            raise ValueError('Voice-model archive checksum mismatch.')
        staged = temporary / 'ready'
        staged.mkdir()
        files = {f"{source['archive']}/{name}": name for name in source['files']}
        with tarfile.open(archive, mode='r|bz2') as bundle:
            for member in bundle:
                filename = files.get(member.name)
                if filename is None:
                    continue
                if not member.isfile():
                    raise ValueError('Voice-model archive contained an unexpected file type.')
                with bundle.extractfile(member) as stream, (staged / filename).open('xb') as output:
                    shutil.copyfileobj(stream, output)
        if notice is not None:
            (staged / 'LICENSE.txt').write_text(notice, encoding='utf-8')
        verify_resources(staged, source, notice=notice)
        staged.rename(destination)


def attribution():
    license_text = (ROOT / 'tools/sensevoice-model-license.txt').read_text(encoding='utf-8')
    return (f"SenseVoiceSmall from FunAudioLLM: {SOURCE['source']}\n"
            f"INT8 ONNX conversion by k2-fsa: {SOURCE['converter']}\n\n{license_text}")


def verify(directory):
    verify_resources(directory, SOURCE, notice=attribution())


def prepare(destination, archive=None):
    prepare_resources(destination, SOURCE, archive, notice=attribution())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=SENSEVOICE_DIR)
    parser.add_argument('--archive', type=Path)
    options = parser.parse_args()
    prepare(options.output, options.archive)
    print('Verified offline SenseVoice INT8 model and license.')
