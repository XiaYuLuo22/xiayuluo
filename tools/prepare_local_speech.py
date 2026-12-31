"""Prepare the pinned Kokoro Mandarin voice for the Windows installer."""
import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import zipfile

from assistant.local_speech import MODEL_DIR
from tools.prepare_sensevoice import ROOT, digest, prepare_resources, verify_resources


SOURCE = json.loads((ROOT / 'tools/voice-sources.json').read_text(encoding='utf-8'))['local_speech']


# GitHub Actions 49396151154, artifact 16812396572, source ce01733.
# The upstream tarball of the same name was replaced on 2026-12-26.
BASELINE_DIGEST = 'b90bceb8aa6c7a3e7721d4dd8212039533a5c97cc5dab49761c51e1a6ccd4f15'


def reuse_baseline(artifact, destination):
    if digest(artifact) != BASELINE_DIGEST:
        raise ValueError('The 0.1.45 Windows artifact does not match its recorded SHA-256.')
    if destination.exists():
        verify(destination)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as work:
        staged = Path(work) / 'ready'
        staged.mkdir()
        package = Path(work) / 'desktop.zip'
        with zipfile.ZipFile(artifact) as outer:
            with outer.open('Xiayuluo-Windows.zip') as src, package.open('xb') as output:
                shutil.copyfileobj(src, output)
        # Only extract the named voice resources with independently pinned hashes.
        with zipfile.ZipFile(package) as inner:
            for name in SOURCE['files']:
                member = 'Xiayuluo/_internal/assistant/local-voice-model/' + name
                with inner.open(member) as src, (staged / name).open('xb') as output:
                    shutil.copyfileobj(src, output)
        verify(staged)
        staged.rename(destination)


def verify(directory):
    verify_resources(directory, SOURCE)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=MODEL_DIR)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--archive', type=Path)
    source.add_argument('--baseline-artifact', type=Path)
    options = parser.parse_args()
    if options.baseline_artifact:
        reuse_baseline(options.baseline_artifact, options.output)
    else:
        prepare_resources(options.output, SOURCE, options.archive)
    print('Verified the bundled Kokoro Mandarin voice and its license.')
