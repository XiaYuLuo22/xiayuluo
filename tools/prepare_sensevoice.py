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


def verify(directory):
    for name, expected in SOURCE['files'].items():
        path = directory / name
        if not path.is_file() or path.is_symlink() or digest(path) != expected:
            raise ValueError(f'SenseVoice resource missing or different from the official file: {name}')
    if not (directory / 'LICENSE.txt').is_file():
        raise ValueError('SenseVoice attribution or license is missing.')


def prepare(destination, archive=None):
    if destination.exists():
        verify(destination)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='xiayuluo-sensevoice-', dir=destination.parent) as name:
        temporary = Path(name)
        if archive is None:
            archive = temporary / 'model.tar.bz2'
            with httpx.stream('GET', SOURCE['url'], follow_redirects=True, timeout=90) as response:
                response.raise_for_status()
                size = 0
                with archive.open('xb') as output:
                    for chunk in response.iter_bytes(65536):
                        size += len(chunk)
                        if size > 170_000_000:
                            raise ValueError('SenseVoice download exceeds its fixed size limit.')
                        output.write(chunk)
        if digest(archive) != SOURCE['sha256']:
            raise ValueError('SenseVoice archive checksum mismatch.')
        staged = temporary / 'ready'
        staged.mkdir()
        with tarfile.open(archive, mode='r:bz2') as bundle:
            for filename in SOURCE['files']:
                member = bundle.getmember(f"{SOURCE['archive']}/{filename}")
                if not member.isfile():
                    raise ValueError('SenseVoice archive contained an unexpected file type.')
                with bundle.extractfile(member) as source, (staged / filename).open('xb') as output:
                    shutil.copyfileobj(source, output)
        license_text = (ROOT / 'tools/sensevoice-model-license.txt').read_text(encoding='utf-8')
        (staged / 'LICENSE.txt').write_text(
            f"SenseVoiceSmall from FunAudioLLM: {SOURCE['source']}\n"
            f"INT8 ONNX conversion by k2-fsa: {SOURCE['converter']}\n\n{license_text}", encoding='utf-8')
        verify(staged)
        staged.rename(destination)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=SENSEVOICE_DIR)
    parser.add_argument('--archive', type=Path)
    options = parser.parse_args()
    prepare(options.output, options.archive)
    print('Verified offline SenseVoice INT8 model and license.')
