import asyncio
from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from assistant.companion import Companion, PetPreferences, casual_greeting
from assistant.memory import MemoryStore
from assistant.pet_region import validate_runs


@pytest.mark.parametrize(('hour', 'expected'), [(8, '早呀，见到你啦。'), (13, '嗨，回来啦。'), (21, '晚上好呀，回来啦。')])
def test_greeting_uses_local_time(hour, expected):
    assert casual_greeting(hour) == expected


def test_size_only_profiles_keep_companionship_enabled_and_saved_choice_survives_restart(tmp_path):
    path = tmp_path / 'desktop-pet.json'
    path.write_text(json.dumps({'size': 'small'}), encoding='utf-8')
    preferences = PetPreferences(tmp_path)
    assert preferences.companion and preferences.size == 'small'
    preferences.save(companion=False)
    restored = PetPreferences(tmp_path)
    assert not restored.companion
    restored.save(companion=True)
    assert PetPreferences(tmp_path).companion
@pytest.mark.asyncio
async def test_companion_continues_without_input_using_its_model_motion(tmp_path, store):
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
    companion = Companion(None, preferences, codex, memory=store, ready=lambda: True, can_begin=lambda: True,
                          clock=lambda: time[0], engine_factory=Engine)
    assert companion.status()['enabled']
    companion.tick()
    assert companion.task is None
    time[0] += Companion.FIRST_TURN
    companion.tick()
    await companion.task
    assert companion.status()['last']['motion'] == 'rabbit'
    utterances.append(companion.status()['last']['message'])
    time[0] += Companion.INTERVAL
    companion.tick()
    await companion.task
    utterances.append(companion.status()['last']['message'])
    assert requests[1] == {'recent_utterances': utterances[:1], 'possible_next_topic': '窗边的花'}
    assert companion.next_at == time[0] + Companion.QUIET_INTERVAL
    preferences.save(companion=False, size='small')
    await companion.interrupt(clear=True)
    time[0] += Companion.INTERVAL * 2
    companion.tick()
    assert companion.task is None and companion.status()['last'] is None
    restored = PetPreferences(tmp_path)
    assert (restored.companion, restored.size) == (False, 'small')
    assert [turn['message'] for turn in store.recent_companion()] == utterances


@pytest.mark.asyncio
async def test_companion_resumes_after_restart_without_repeating_or_saving_silence(tmp_path):
    path = tmp_path / 'memory.sqlite3'
    said = '我想折一条蓝色纸船。'
    replies = iter([(said, '纸船'), ('我想折一条蓝色纸船！', '纸船'), ('  ', '安静一会儿'),
                    ('纸船可以放在窗边。', '窗边')])
    requests = []
    preferences = PetPreferences(tmp_path)
    codex = SimpleNamespace(lock=asyncio.Lock(), available=lambda: (True, ''))

    class Engine:
        def __init__(self, *_):
            pass

        async def events(self, prompt):
            requests.append(json.loads(prompt))
            message, topic = next(replies)
            yield {'type': 'text', 'text': json.dumps({'message': message, 'next_topic': topic, 'motion': 'still'})}

    def start(memory):
        return Companion(None, preferences, codex, memory=memory, ready=lambda: True, can_begin=lambda: True,
                         engine_factory=Engine)

    async def advance(companion):
        companion.next_at = 0
        companion.tick()
        await companion.task

    with closing(MemoryStore(path)) as original:
        companion = start(original)
        await advance(companion)
        await companion.interrupt(clear=True)
    with closing(MemoryStore(path)) as reopened:
        restored = start(reopened)
        assert restored.status()['last'] is None
        await advance(restored)
        assert requests[-1] == {'recent_utterances': [said], 'possible_next_topic': '纸船'}
        await advance(restored)
        assert not restored.status()['last']['message']
        assert [line['message'] for line in reopened.recent_companion()] == [said]
        await advance(restored)
        assert restored.status()['last']['message'] == '纸船可以放在窗边。'
        assert [line['message'] for line in reopened.recent_companion()] == [said, '纸船可以放在窗边。']
        assert not reopened.sessions() and not reopened.list()


@pytest.mark.asyncio
async def test_idle_chat_uses_persistent_style_summary_and_waits_on_service_script(tmp_path):
    requests = []
    preferences = PetPreferences(tmp_path)
    codex = SimpleNamespace(lock=asyncio.Lock(), available=lambda: (True, ''))

    class Engine:
        def __init__(self, *_):
            pass

        async def events(self, prompt):
            requests.append(json.loads(prompt))
            yield {'type': 'text', 'text': '{"message":"您好！有什么可以帮您？","motion":"wave","next_topic":""}'}

    clock = lambda: 10.0
    path = tmp_path / 'memory.sqlite3'
    with closing(MemoryStore(path)) as memory:
        companion = Companion(None, preferences, codex, memory=memory, ready=lambda: True,
                              can_begin=lambda: True, engine_factory=Engine, clock=clock)
        session = memory.create_session()['id']
        text = '楼下的蓝色小茶馆开门啦！'
        memory.append(session, 'user', text)
        for _ in range(30):
            companion.learn_chat(text)
        assert companion.next_at == clock() + Companion.INTERVAL
        assert memory.delete_session(session)
        preferences.save(companion=False)
        for _ in range(24):
            companion.learn_chat('这段话超过了二十四个汉字，因此会改变统计结果，只在开关开启时采用。')
        preferences.save(companion=True)

    with closing(MemoryStore(path)) as restored:
        assert restored.db.execute('SELECT count(*) FROM companion_style').fetchone()[0] == 24
        companion = Companion(None, preferences, codex, memory=restored, ready=lambda: True,
                              can_begin=lambda: True, engine_factory=Engine, clock=clock)
        companion.next_at = 0
        companion.tick()
        await companion.task
        assert requests == [{'recent_utterances': [], 'possible_next_topic': '',
                             'conversation_style': {'length': '偏短', 'tone': '轻松，偶尔带语气词'}}]
        assert not companion.status()['last']['message'] and not restored.recent_companion()
        assert companion.next_at == clock() + Companion.QUIET_INTERVAL
        restored.clear()
        assert restored.companion_style() is None


@pytest.mark.asyncio
async def test_companion_cancels_owned_turn_and_rejects_non_pet_actions(tmp_path, store):
    started = asyncio.Event()
    released = asyncio.Event()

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
    companion = Companion(None, PetPreferences(tmp_path), codex, memory=store, ready=lambda: True, can_begin=lambda: True,
                          engine_factory=Engine)
    companion.next_at = 0
    companion.tick()
    await started.wait()
    await companion.interrupt()
    assert released.is_set() and companion.task is None
    companion.next_at = 0
    companion.tick()
    await companion.task
    assert companion.status()['last'] is None
    assert not store.recent_companion()


@pytest.mark.parametrize('runs', ([[1, 0, 2], [0, 0, 2]], [[0, 2, 5], [0, 3, 6]], [[0, 0, 9]], [[True, 0, 1]]))
def test_window_region_rejects_outside_or_overlapping_runs(runs):
    validate_runs(8, 8, [[0, 0, 2], [0, 6, 8], [1, 6, 8]])
    with pytest.raises(ValueError):
        validate_runs(8, 8, runs)
