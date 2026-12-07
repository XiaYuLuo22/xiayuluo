"""Extract a speaker-balanced, labelled sample from the pinned AISHELL-1 test archive."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
from zipfile import ZipFile


ARCHIVE_SHA256 = '9d2f937567a430417f0e85a5748fa1aa71de690b23cbb9803359e1db66273b6b'
SOURCE = 'https://github.com/outliner/asr-cpu-benchmark-2026/releases/tag/v2026-10-23'


def prepare(path, output):
    if sha256(path.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise ValueError('AISHELL-1 test archive SHA-256 did not match the pinned release.')
    output.mkdir(exist_ok=True)
    by_speaker = defaultdict(list)
    samples = []
    with ZipFile(path) as archive:
        manifest = archive.read('AISHELL-1/manifest.jsonl').decode('utf-8')
        for line in manifest.splitlines():
            row = json.loads(line)
            utterance = re.fullmatch(r'BAC009(S\d{4})W\d{4}', row['utt_id'])
            if not utterance or utterance[1] != row['speaker_id'] or row['split'] != 'test' or not row['reference_raw'].strip():
                raise ValueError(f'Unexpected annotated utterance: {row["utt_id"]}')
            by_speaker[row['speaker_id']].append(row)
        for speaker in sorted(by_speaker):
            rows = sorted(by_speaker[speaker], key=lambda row: (row['duration_s'], row['utt_id']))
            if len(rows) < 3:
                raise ValueError(f'The test archive has fewer than three recordings for {speaker}.')
            for quantile in (1, 3, 5):
                row = rows[len(rows) * quantile // 6]
                filename = row['utt_id'] + '.wav'
                wav = archive.read('AISHELL-1/wav/' + filename)
                if sha256(wav).hexdigest() != row['sha256']:
                    raise ValueError(f'AISHELL-1 audio did not match the annotated manifest: {filename}')
                (output / filename).write_bytes(wav)
                samples.append({'wav': filename, 'text': row['reference_raw'], 'speaker': speaker,
                                'duration_s': row['duration_s'], 'sha256': row['sha256']})
    (output / 'recordings.jsonl').write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in samples), encoding='utf-8')
    (output / 'source.txt').write_text(
        f'AISHELL-1 (OpenSLR 33, Apache-2.0) test recordings. {len(samples)} labelled utterances from '
        f'{len(by_speaker)} speakers, three per speaker balanced by duration. Unmodified WAVs, pinned archive {SOURCE}. '
        'The benchmark estimates speech endpoints with its VAD and uses no microphone. The dataset contains no project commands.\n',
        encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    prepare(args.archive, args.output)
