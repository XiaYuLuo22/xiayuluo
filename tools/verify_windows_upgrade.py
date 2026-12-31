"""Install two Windows test packages in order and check isolated user data."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from assistant import __version__
from assistant.memory import MemoryStore
from assistant.training_storage import AREAS, TrainingStorage
from assistant.updates import version
from tools.smoke_windows_app import PET_FILES, smoke


def trace(message):
    print(f'::notice title=Overinstall stage::{message}', file=sys.stderr, flush=True)


def install(installer, program_dir, training, pack):
    env = dict(os.environ, ASSISTANT_TRAINING_DIR=str(training))
    log = program_dir.parent / f'setup-{pack}.log'
    trace(f'Install {pack} package')
    try:
        subprocess.run([str(installer.resolve()), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
                       '/NOICONS', f'/DIR={program_dir}', f'/LOG={log}'], check=True, timeout=180, env=env)
    except (subprocess.SubprocessError, OSError) as error:
        detail = ''
        if log.is_file():
            with log.open('rb') as stream:
                stream.seek(max(0, log.stat().st_size - 1800))
                detail = ' '.join(stream.read(1800).decode('utf-8', errors='replace').split())
        raise RuntimeError(f'Install {pack} package: {type(error).__name__}. {detail}') from error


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
        preferences = {}
        if version(baseline) >= (0, 1, 45):
            preferences = {
                'desktop-pet.json': {'size': 'small', 'companion': False},
                'automation.json': {'mode': 'manual'},
                'mouse-learning.json': {'enabled': False},
                'voice-input.json': {'device': None, 'sensitivity': 'headset', 'endpoint_ms': 1200},
            }
            for name, value in preferences.items():
                (user_data / name).write_text(json.dumps(value), encoding='utf-8')
            buttons = training / 'models' / 'mouse-buttons.json'
            buttons.write_text(json.dumps({'b' * 64: 4}), encoding='utf-8')
            assets.append(buttons)
        before = [hashlib.sha256(asset.read_bytes()).hexdigest() for asset in assets]
        saved_line = '我想折一条蓝色纸船。' if version(baseline) >= (0, 1, 32) else None

        install(old, program, training, 'baseline')
        legacy_voice = program / '_internal/assistant/character-voice-model'
        old_voice_files = list(legacy_voice.glob('*'))
        if old_voice_files:
            unrecognized = legacy_voice / 'user-fixture.txt'
            unrecognized.write_text('User file in the app directory.', encoding='utf-8')
        voice_profile = user_data / 'speech.json'
        voice_settings = b'{"schema":1,"enabled":true,"voice_id":"azure-speech-xiaoyi"}'
        voice_profile.write_bytes(voice_settings)
        breeze_profile = user_data / 'breeze-speech.json'
        output_id = 'a' * 24
        if version(baseline) >= (0, 1, 43):
            breeze_settings = json.dumps({'schema': 1, 'enabled': False, 'device': output_id}).encode()
            breeze_profile.write_bytes(breeze_settings)
        else:
            breeze_settings = None
        memory = MemoryStore(user_data / 'memory.sqlite3')
        try:
            session = memory.create_session()['id']
            history = ['覆盖测试中的问题', '覆盖测试中的旧回答']
            memory.append(session, 'user', history[0])
            memory.append(session, 'assistant', history[1])
            tiers = {tier: '覆盖测试 ' + tier for tier in ('first', 'second', 'permanent')}
            for tier, text in tiers.items():
                memory.add(tier, text)
            if saved_line:
                memory.append_companion(saved_line, '纸船')
            else:
                # Start with the database schema used before the companion archive.
                with memory.db:
                    memory.db.execute('DROP TABLE companion_history')
            if version(baseline) < (0, 1, 42):
                with memory.db:
                    memory.db.execute('DROP TABLE companion_style')
        finally:
            memory.close()

        def check(client, base, headers):
            current = client.get(f'{base}/api/sessions/{session}', headers=headers).raise_for_status().json()
            items = client.get(base + '/api/memories', headers=headers).raise_for_status().json()['items']
            if ([item['content'] for item in current['messages']] != history
                    or not set(tiers.items()) <= {(item['tier'], item['content']) for item in items}):
                raise RuntimeError('A package did not read the original conversation and saved memories.')
            status = client.get(f'{base}/api/status', params={'session_id': session}, headers=headers).raise_for_status().json()
            if preferences:
                learned = client.get(base + '/api/mouse-learning', headers=headers).raise_for_status().json()
                if learned['enabled'] or learned['samples'] != 4 or learned['targets'] != 1:
                    raise RuntimeError('Legacy mouse learning counters or pause preference changed.')
                if status['automation']['mode'] != 'manual' or status['mouse_control']['enabled']:
                    raise RuntimeError('The control policy did not survive the upgrade.')
            if status['memory']['temporary'] != 0:
                raise RuntimeError('The in-memory context did not reset on process startup.')
            if breeze_settings is not None:
                speech = client.get(f'{base}/api/breeze-speech', headers=headers).raise_for_status().json()
                if speech['output_id'] != output_id or speech['enabled']:
                    raise RuntimeError('A package did not preserve the former output choice and playback switch.')
                if status['runtime']['version'] == __version__ and (speech['voice_source'] != 'local' or not speech['voice_ready']):
                    raise RuntimeError('The overinstalled app did not make the local voice available.')

        command = [str(program / 'Xiayuluo.exe')]
        trace('Start and inspect the installed baseline')
        # The baseline may ship an earlier character and runtime. Its installer
        # hash is checked by the workflow before verifying the carried-over data.
        smoke(command, baseline, data_dir=user_data, training_dir=training, check=check, check_pet_files=False)
        install(new, program, training, 'candidate')
        trace('Start and inspect the installed candidate')
        new_result = smoke(command, __version__, data_dir=user_data, training_dir=training, check=check)
        if any(asset.exists() for asset in old_voice_files):
            raise RuntimeError('Overinstall left behind an old bundled text-to-speech model file.')
        if old_voice_files and unrecognized.read_text(encoding='utf-8') != 'User file in the app directory.':
            raise RuntimeError('Overinstall modified an unrecognized file during old model cleanup.')
        for name, value in preferences.items():
            if json.loads((user_data / name).read_text(encoding='utf-8')) != value:
                raise RuntimeError(f'Changed settings: {name}')
        if voice_profile.read_bytes() != voice_settings:
            raise RuntimeError('Overinstall modified the old user voice settings.')
        if breeze_settings is not None and breeze_profile.read_bytes() != breeze_settings:
            raise RuntimeError('Overinstall rewrote an existing Breeze voice preference file.')
        database = sqlite3.connect(user_data / 'memory.sqlite3')
        try:
            companion = database.execute('SELECT message, next_topic FROM companion_history LIMIT 1').fetchone()
            if companion != ((saved_line, '纸船') if saved_line else None):
                raise RuntimeError('The overinstalled app did not preserve the companion archive.')
            style_columns = {column[1] for column in database.execute('PRAGMA table_info(companion_style)')}
            if not {'short', 'casual'} <= style_columns:
                raise RuntimeError('The overinstalled app did not initialize companion style storage.')
        finally:
            database.close()
        source = Path(__file__).parents[1] / 'assistant/static/pet'
        hashes = {name: hashlib.sha256((source / name).read_bytes()).hexdigest() for name in PET_FILES}
        if hashes != new_result.get('desktop_pet_assets_sha256'):
            raise RuntimeError('The overinstalled app did not serve the new Live2D desktop pet.')
        if [hashlib.sha256(asset.read_bytes()).hexdigest() for asset in assets] != before:
            raise RuntimeError('A package modified the training fixtures.')
    return {'baseline': baseline, 'candidate': __version__, 'same_install_directory': True,
            'retained_preferences': list(preferences), 'legacy_buttons_read': bool(preferences),
            'saved_history_and_memory': 'passed', 'training_sha256': 'passed',
            'companion_history_schema': 'passed', 'companion_history_retained': bool(saved_line),
            'companion_style_schema': 'passed',
            'temporary_memory_reset_after_restart': True, 'desktop_pet_assets_sha256': hashes,
            'old_voice_assets_removed': len(old_voice_files), 'saved_voice_settings_unchanged': True,
            'breeze_output_and_switch_retained': breeze_settings is not None,
            'scope': 'Windows hosted runner, manual EXE overinstall, isolated fixture data'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--baseline-version', required=True)
    args = parser.parse_args()
    try:
        result = verify(args.baseline, args.candidate, args.baseline_version)
    except Exception as error:
        message = ' '.join(str(error).split())[:1600].replace('%', '%25')
        print(f'::error title=Windows overinstall failed::{message}', file=sys.stderr, flush=True)
        raise
    print(json.dumps(result))


if __name__ == '__main__':
    main()
