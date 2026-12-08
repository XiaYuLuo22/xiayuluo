"""Prepare the pinned offline Mandarin and English voice for the installer."""
import argparse
import json
from pathlib import Path

from tools.prepare_sensevoice import ROOT, prepare_resources, verify_resources


CHARACTER_VOICE_DIR = ROOT / 'assistant/character-voice-model'
SOURCE = json.loads((ROOT / 'tools/voice-sources.json').read_text(encoding='utf-8'))['character_voice']


def verify(directory):
    verify_resources(directory, SOURCE)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=CHARACTER_VOICE_DIR)
    parser.add_argument('--archive', type=Path)
    options = parser.parse_args()
    prepare_resources(options.output, SOURCE, options.archive)
    print('Verified bundled MeloTTS model and MIT license.')
