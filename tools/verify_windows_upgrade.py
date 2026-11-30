"""Install two Windows test packages in order and check isolated user data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from assistant import __version__
from assistant.memory import MemoryStore
from assistant.training_storage import AREAS, TrainingStorage
from tools.smoke_windows_app import smoke


def install(installer, program_dir, training):
    env = dict(os.environ, ASSISTANT_TRAINING_DIR=str(training))
    subprocess.run([str(installer.resolve()), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
                   '/NOICONS', f'/DIR={program_dir}'], check=True, timeout=180, env=env)


def verify(old, new, baseline):
    if sys.platform != 'win32':
        raise ValueError('The installer upgrade check requires Windows.')
    with TemporaryDirectory(prefix='xiayuluo-overinstall-') as directory:
        root = Path(directory)
        program, user_data = root / 'program', root / 'profile'
        user_data.mkdir()
        storage = TrainingStorage(root / 'training', location_file=root / 'training-location.json')
        training = storage.ensure()
        assets = [training / area / 'fixture.bin' for area in AREAS]
        for asset in assets:
            asset.write_bytes(asset.parent.name.encode())
        before = [hashlib.sha256(asset.read_bytes()).hexdigest() for asset in assets]

        install(old, program, training)
        memory = MemoryStore(user_data / 'memory.sqlite3')
        try:
            session = memory.create_session()['id']
            history = ['覆盖测试中的问题', '覆盖测试中的旧回答']
            memory.append(session, 'user', history[0])
            memory.append(session, 'assistant', history[1])
            tiers = {tier: '覆盖测试 ' + tier for tier in ('first', 'second', 'permanent')}
            for tier, text in tiers.items():
                memory.add(tier, text)
        finally:
            memory.close()

        def check(client, base, headers):
            current = client.get(f'{base}/api/sessions/{session}', headers=headers).raise_for_status().json()
            items = client.get(base + '/api/memories', headers=headers).raise_for_status().json()['items']
            if ([item['content'] for item in current['messages']] != history
                    or not set(tiers.items()) <= {(item['tier'], item['content']) for item in items}):
                raise RuntimeError('A package did not read the original conversation and saved memories.')

        command = [str(program / 'Xiayuluo.exe')]
        smoke(command, baseline, data_dir=user_data, training_dir=training, check=check)
        install(new, program, training)
        smoke(command, __version__, data_dir=user_data, training_dir=training, check=check)
        if [hashlib.sha256(asset.read_bytes()).hexdigest() for asset in assets] != before:
            raise RuntimeError('A package modified the training fixtures.')
    return {'baseline': baseline, 'candidate': __version__, 'same_install_directory': True,
            'saved_history_and_memory': 'passed', 'training_sha256': 'passed',
            'scope': 'Windows hosted runner, manual EXE overinstall, isolated fixture data'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--baseline-version', required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.baseline, args.candidate, args.baseline_version)))


if __name__ == '__main__':
    main()
