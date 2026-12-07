import asyncio
import json
from types import SimpleNamespace

import pytest

from assistant.companion import Companion, PetPreferences
from assistant.pet_region import validate_runs


@pytest.mark.asyncio
async def test_companion_continues_without_input_using_its_model_motion(tmp_path):
    time = [0.0]
    utterances, requests = [], []
    preferences = PetPreferences(tmp_path)

    class Engine:
        def __init__(self, settings, workspace):
            self.schema = json.loads((workspace / 'decision-schema.json').read_text())

        async def events(self, prompt):
            requests.append(json.loads(prompt))
            assert 'rabbit' in self.schema['properties']['motion']['enum']
            number = len(requests)
            yield {'type': 'text', 'text': json.dumps({
                'message': f'我想到第 {number} 个小话题。', 'motion': 'rabbit', 'next_topic': '窗边的花',
            })}

    codex = SimpleNamespace(lock=asyncio.Lock(), available=lambda: (True, ''))
    companion = Companion(None, preferences, codex, ready=lambda: True, can_begin=lambda: True,
                          publish=utterances.append, clock=lambda: time[0], engine_factory=Engine)
    assert companion.status()['enabled']
    companion.tick()
    assert companion.task is None
    time[0] += Companion.FIRST_TURN
    companion.tick()
    await companion.task
    assert companion.status()['last']['motion'] == 'rabbit'
    time[0] += Companion.INTERVAL
    companion.tick()
    await companion.task
    assert len(utterances) == 2
    assert requests[1] == {'recent_utterances': utterances[:1], 'possible_next_topic': '窗边的花'}
    preferences.save(companion=False, size='small')
    await companion.interrupt(clear=True)
    time[0] += Companion.INTERVAL * 2
    companion.tick()
    assert companion.task is None and companion.status()['last'] is None
    restored = PetPreferences(tmp_path)
    assert (restored.companion, restored.size) == (False, 'small')


@pytest.mark.asyncio
async def test_companion_cancels_owned_turn_and_rejects_non_pet_actions(tmp_path):
    started = asyncio.Event()
    released = asyncio.Event()
    utterances = []

    class Engine:
        def __init__(self, *_):
            pass

        async def events(self, _):
            started.set()
            try:
                await released.wait()
                yield {'type': 'text', 'text': '{"message":"不应播放","motion":"desktop_click","next_topic":""}'}
            finally:
                released.set()

    codex = SimpleNamespace(lock=asyncio.Lock(), available=lambda: (True, ''))
    companion = Companion(None, PetPreferences(tmp_path), codex, ready=lambda: True, can_begin=lambda: True,
                          publish=utterances.append, engine_factory=Engine)
    companion.next_at = 0
    companion.tick()
    await started.wait()
    await companion.interrupt()
    assert released.is_set() and companion.task is None
    companion.next_at = 0
    companion.tick()
    await companion.task
    assert not utterances and companion.status()['last'] is None


@pytest.mark.parametrize('runs', ([[1, 0, 2], [0, 0, 2]], [[0, 2, 5], [0, 3, 6]], [[0, 0, 9]], [[True, 0, 1]]))
def test_window_region_rejects_outside_or_overlapping_runs(runs):
    validate_runs(8, 8, [[0, 0, 2], [0, 6, 8], [1, 6, 8]])
    with pytest.raises(ValueError):
        validate_runs(8, 8, runs)
