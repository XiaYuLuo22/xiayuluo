"""Prepare the pinned Kokoro Mandarin voice for the Windows installer."""
import argparse
import json
from pathlib import Path

from assistant.local_speech import MODEL_DIR
from tools.prepare_sensevoice import ROOT, prepare_resources, verify_resources


SOURCE = json.loads((ROOT / 'tools/voice-sources.json').read_text(encoding='utf-8'))['local_speech']


def verify(directory):
    verify_resources(directory, SOURCE)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=MODEL_DIR)
    parser.add_argument('--archive', type=Path)
    options = parser.parse_args()
    prepare_resources(options.output, SOURCE, options.archive)
    print('Verified the bundled Kokoro Mandarin voice and its license.')
