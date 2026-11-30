"""Prepare labelled public AISHELL-1 test recordings for offline comparison."""
import argparse
import json
from pathlib import Path
import re
import subprocess

import httpx


VIEWER = 'https://datasets-server.huggingface.co'
CATALOG = 'https://huggingface.co'
AISHELL_MIRRORS = ('openslr/aishell', 'csukuangfj/aishell')


def public_aishell_mirrors(client):
    yield from AISHELL_MIRRORS
    try:
        listing = client.get(CATALOG + '/api/datasets', params={'search': 'aishell', 'limit': 40})
        mirrors = listing.raise_for_status().json()
    except (httpx.HTTPError, ValueError) as error:
        reason = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
        print(f'::notice title=AISHELL catalog::{reason}')
        return
    for mirror in mirrors:
        dataset = mirror.get('id', '')
        if (dataset in AISHELL_MIRRORS or mirror.get('private') or mirror.get('gated')
                or 'license:apache-2.0' not in mirror.get('tags', [])
                or not re.fullmatch(r'[\w.-]+/aishell(?:[-_]?1)?', dataset, flags=re.IGNORECASE)):
            continue
        try:
            card = client.get(f'{CATALOG}/datasets/{dataset}/raw/main/README.md').raise_for_status().text.casefold()
        except httpx.HTTPError:
            continue
        if 'openslr.org/33' in card or 'openslr.org/resources/33' in card:
            yield dataset


def aishell_rows(client):
    for dataset in public_aishell_mirrors(client):
        try:
            response = client.get(VIEWER + '/splits', params={'dataset': dataset})
            splits = response.raise_for_status().json()['splits']
            split = next(item for item in splits if item['split'] == 'test')
        except (httpx.HTTPError, KeyError, StopIteration, TypeError, ValueError) as error:
            reason = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
            print(f'::notice title=AISHELL splits::{dataset} {reason}')
            continue
        selected = {'dataset': dataset, 'config': split['config'], 'split': 'test'}
        for path, params in (('/rows', {**selected, 'offset': 0, 'length': 32}), ('/first-rows', selected)):
            try:
                response = client.get(VIEWER + path, params=params)
                rows = response.raise_for_status().json()['rows']
                if rows:
                    return dataset, split['config'], rows[:32]
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
                reason = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
                print(f'::notice title=AISHELL rows::{dataset} {path} {reason}')
    return None, None, []


def download_clip(client, url, target):
    source = httpx.URL(url)
    if (source.scheme != 'https' or source.host != 'datasets-server.huggingface.co'
            or not source.path.startswith(('/assets/', '/cached-assets/'))):
        raise ValueError('Unexpected audio asset URL from the dataset viewer.')
    with client.stream('GET', source) as response:
        response.raise_for_status()
        size = 0
        with target.open('xb') as output:
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > 6 * 1024 * 1024:
                    raise ValueError('Audio sample exceeds the size limit.')
                output.write(chunk)


def prepare(directory, fallback):
    with httpx.Client(timeout=15) as client:
        dataset, config, rows = aishell_rows(client)
        entries = []
        for record in rows:
            index = record.get('row_idx')
            if type(index) is not int or index < 0:
                continue
            row = record['row']
            text = row.get('text') or row.get('transcript') or row.get('sentence')
            audio = row.get('audio')
            if isinstance(audio, list) and audio:
                audio = audio[0]
            if not isinstance(text, str) or not text.strip() or not isinstance(audio, dict):
                continue
            source = directory / f'clip-{index}.audio'
            target = source.with_suffix('.wav')
            try:
                download_clip(client, audio['src'], source)
                subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-i', str(source),
                                '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', str(target)],
                               check=True, timeout=15, stderr=subprocess.DEVNULL)
            except (httpx.HTTPError, subprocess.SubprocessError, ValueError, KeyError, OSError) as error:
                reason = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
                print(f'::notice title=AISHELL audio::{dataset}, row {index}, {reason}')
                break
            finally:
                source.unlink(missing_ok=True)
            entries.append({'wav': target.name, 'text': text})
    if entries:
        source = (f'{len(entries)} labelled AISHELL-1 test rows from `{dataset}` / `{config}` via the Dataset Viewer. '
                  'The original corpus is [OpenSLR SLR33](https://www.openslr.org/33/). '
                  'The replay covers a first-row sample rather than the full test split. Project command cases are separate.')
    else:
        entries = [{'wav': str(fallback.resolve())}]
        source = ('The labelled AISHELL-1 rows were unavailable. '
                  'Replay input is the shared sherpa-onnx vendor sample without independent transcript labels.')
    (directory / 'source.txt').write_text(source + '\n', encoding='utf-8')
    (directory / 'recordings.jsonl').write_text(
        ''.join(json.dumps(entry, ensure_ascii=False) + '\n' for entry in entries), encoding='utf-8')
    print(source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('fallback', type=Path)
    args = parser.parse_args()
    prepare(args.directory, args.fallback)


if __name__ == '__main__':
    main()
