"""Optional full-browser acceptance tests with controlled model and desktop fixtures.

Install .[test,browser] and set ASSISTANT_BROWSER to your Chromium executable,
or run `python -m playwright install chromium` for the Playwright-managed browser.
"""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import sys
from threading import Thread
import time

import httpx
import pytest
import uvicorn

from assistant.config import Settings
from assistant.server import create_app
from test_tools import FakeDesktop

playwright_api = pytest.importorskip("playwright.sync_api")

MARKDOWN_SAMPLE = '''## 功能检查

- **流式**内容
- 普通条目

```python
print("<script>这只是代码</script>")
```

| 项目 | 状态 | 说明 | 版本 | 来源 | 备注 |
| --- | --- | --- | --- | --- | --- |
| Markdown | 就绪 | 浏览器检查 | 固定 | 官方 | 本地 |

[正常链接](https://github.com/markedjs/marked)
[危险链接](javascript:alert%281%29)
![远程图片](https://blocked.invalid/track.png)

<script>window.markdownExploit = true</script>
<img src="https://blocked.invalid/other.png" onerror="window.markdownExploit = true">
<iframe src="https://blocked.invalid/frame"></iframe>
<form><input name="token"><button onclick="window.markdownExploit = true">操作</button></form>
<p class="sr-only" style="display:none" onclick="window.markdownExploit = true">样式属性不得沿用</p>
'''


class SlowModelStream(httpx.AsyncByteStream):
    def __init__(self, parts=None):
        self.parts = parts or ['你好', '，这是流式', '回复。']

    async def __aiter__(self):
        for content in self.parts:
            payload = {'choices': [{'delta': {'content': content}, 'finish_reason': None}]}
            yield ('data: ' + json.dumps(payload, ensure_ascii=False) + '\n\n').encode()
            await asyncio.sleep(.5)
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


@pytest.fixture
def browser_app(tmp_path):
    model_requests = []
    def handler(request):
        model_requests.append(request)
        prompt = json.loads(request.content)['messages'][-1]['content']
        parts = ['## 功能检查\n\n', MARKDOWN_SAMPLE[len('## 功能检查\n\n'):]] if '展示排版测试' in prompt else None
        return httpx.Response(200, stream=SlowModelStream(parts), headers={'Content-Type': 'text/event-stream'})
    app = create_app(Settings(api_key='fixture-only', chat_provider='api', data_dir=str(tmp_path), codex_workspace=str(tmp_path), approval_mode='manual'),
                     transport=httpx.MockTransport(handler))
    app.state.desktop.enabled = True
    app.state.desktop.driver = FakeDesktop()
    app.state.codex.command_prefix = lambda: [sys.executable, str(Path(__file__).parent / 'fake_codex.py')]
    app.state.codex_chat.command_prefix = app.state.codex.command_prefix
    app.state.model_requests = model_requests
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
    thread = Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(.01)
    assert server.started, 'Test HTTP server failed to start'
    yield f'http://127.0.0.1:{port}', app
    server.should_exit = True
    thread.join(timeout=5)
    sock.close()


@contextmanager
def browser_room(browser_app, *, software_webgl=False):
    url, _ = browser_app
    with playwright_api.sync_playwright() as playwright:
        executable = os.getenv('ASSISTANT_BROWSER') or shutil.which('chromium') or shutil.which('google-chrome')
        options = ['--enable-unsafe-swiftshader'] if software_webgl else []
        browser = playwright.chromium.launch(executable_path=executable, headless=True, args=options)
        page = browser.new_page(viewport={'width': 1440, 'height': 960})
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(url)
        playwright_api.expect(page.locator('#model-status')).to_contain_text('已配置')
        yield page
        assert not errors, errors
        browser.close()


@pytest.fixture
def room_page(browser_app):
    with browser_room(browser_app) as page:
        yield page


@pytest.fixture
def page(browser_app):
    with browser_room(browser_app) as page:
        page.locator('[data-view="chat"]').click()
        yield page


def test_room_opens_without_chat_composer_and_returns_to_the_same_conversation(room_page, browser_app):
    page = room_page
    _, app = browser_app
    session = app.state.memory.create_session()['id']
    app.state.memory.append(session, 'user', '上次的对话内容')
    page.reload()
    playwright_api.expect(page.locator('#view-home')).to_be_visible()
    playwright_api.expect(page.locator('#view-home h1')).to_have_text('夏鱼洛')
    playwright_api.expect(page.locator('#chat-form')).to_be_hidden()
    playwright_api.expect(page.locator('#session-list')).to_be_hidden()
    playwright_api.expect(page.locator('[data-view="home"]')).to_have_attribute('aria-current', 'page')
    artwork = page.locator('#pet-character img')
    playwright_api.expect(artwork).to_have_js_property('naturalWidth', 560)
    playwright_api.expect(artwork).to_have_js_property('naturalHeight', 700)
    playwright_api.expect(artwork).to_have_attribute('alt', 'Mao 桌宠')
    shortcuts = page.get_by_role('group', name='房间快捷操作')
    playwright_api.expect(shortcuts.locator('button')).to_have_count(5)
    playwright_api.expect(page.locator('#desktop-pet-toggle')).to_be_hidden()
    page.get_by_role('button', name='和桌宠打招呼').press('Enter')
    playwright_api.expect(page.locator('#pet-reaction')).to_have_text('嗨。')
    assert not app.state.model_requests
    page.set_viewport_size({'width': 390, 'height': 844})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#room-chat').click()
    playwright_api.expect(page.locator('#prompt')).to_be_visible()
    playwright_api.expect(page.locator('#messages')).to_contain_text('上次的对话内容')
    page.locator('#prompt').fill('留在这次会话里的草稿')
    page.locator('#brand-home').click()
    playwright_api.expect(page.locator('#view-home')).to_be_visible()
    playwright_api.expect(page.locator('#chat-form')).to_be_hidden()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#prompt')).to_have_value('留在这次会话里的草稿')
    assert len(app.state.memory.sessions()) == 1


def test_desktop_pet_shortcuts_restore_room_and_keep_chat_draft(room_page, browser_app):
    page = room_page
    _, app = browser_app
    changes = []

    async def resize(enabled):
        changes.append(enabled)

    app.state.presentation = 'desktop'
    app.state.native_window_open = True
    app.state.set_desktop_pet = resize
    page.reload()
    page.locator('#room-chat').click()
    page.locator('#prompt').fill('桌宠里的原草稿')
    page.locator('#brand-home').click()
    switch = page.locator('#desktop-pet-toggle')
    switch.click()
    playwright_api.expect(switch).to_have_text('回到房间')
    page.set_viewport_size({'width': 365, 'height': 420})
    assert page.evaluate('''() => {
        const root = document.documentElement;
        return root.scrollWidth <= innerWidth && root.scrollHeight <= innerHeight
            && getComputedStyle(root).backgroundColor === 'rgba(0, 0, 0, 0)';
    }''')
    page.mouse.move(-5, -5)
    playwright_api.expect(page.locator('#room-chat')).to_have_css('opacity', '0')
    page.locator('#pet-character').press('Tab')
    playwright_api.expect(page.locator('#room-command')).to_be_focused()
    playwright_api.expect(page.locator('#room-chat')).to_have_css('opacity', '1')
    assert page.locator('.room-shortcuts').evaluate('''(tiles) => {
        const buttons = [...tiles.querySelectorAll('button'), document.querySelector('#desktop-pet-toggle')];
        const bounds = buttons.map(button => button.getBoundingClientRect());
        return bounds.length === 6 && new Set(bounds.map(box => box.top)).size >= 3
            && bounds.filter(box => box.left < innerWidth / 2).length === 3
            && bounds.every(box => box.left > 0 && box.right < innerWidth && box.top > 0 && box.bottom < innerHeight);
    }''')
    pet = page.locator('#pet-character')
    assert pet.evaluate('''(character) => {
        const bounds = character.getBoundingClientRect();
        return bounds.height > bounds.width && bounds.top > 0 && bounds.bottom <= innerHeight;
    }''')
    playwright_api.expect(page.locator('.topbar')).to_be_hidden()
    playwright_api.expect(page.locator('.room-stage-copy')).to_be_hidden()
    stage_box = pet.bounding_box()
    x, y = stage_box['x'] + stage_box['width'] / 2, stage_box['y'] + stage_box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 35, y - 18, steps=5)
    page.mouse.up()
    playwright_api.expect(page.locator('#pet-reaction')).to_be_empty()
    pet.click()
    playwright_api.expect(page.locator('#pet-reaction')).to_have_text('嗨。')
    page.locator('#room-command').click()
    playwright_api.expect(page.locator('#command-dialog')).to_be_visible()
    playwright_api.expect(page.locator('.topbar')).to_be_visible()
    page.keyboard.press('Escape')
    playwright_api.expect(page.locator('#command-dialog')).to_be_hidden()
    page.keyboard.press('F8')
    playwright_api.expect(switch).to_have_text('回到房间')
    page.keyboard.press('Escape')
    playwright_api.expect(switch).to_have_text('桌宠模式')
    page.keyboard.press('F8')
    playwright_api.expect(switch).to_have_text('回到房间')
    pet.hover()
    page.locator('#room-chat').click()
    playwright_api.expect(page.locator('#prompt')).to_have_value('桌宠里的原草稿')
    playwright_api.expect(page.locator('.topbar')).to_be_visible()
    assert changes == [True, False, True, False, True, False]
    assert not app.state.model_requests


def test_companion_starts_in_pet_mode_and_drives_mao_without_input(browser_app):
    _, app = browser_app
    changes = []

    async def mode(enabled):
        changes.append(enabled)

    async def resize(size):
        changes.append(size)

    app.state.presentation = 'desktop'
    app.state.native_window_open = True
    app.state.set_desktop_pet = mode
    app.state.resize_desktop_pet = resize
    app.state.desktop_pet_start_pending = True
    with browser_room(browser_app, software_webgl=True) as page:
        page.set_viewport_size({'width': 380, 'height': 480})
        pet = page.locator('#pet-character')
        playwright_api.expect(page.locator('body.desktop-pet')).to_be_visible()
        playwright_api.expect(pet).to_have_attribute('data-animated', 'true')
        page.evaluate('''() => {
            const pet = document.querySelector('#pet-character');
            const model = Live2DCubismCore.Model.prototype;
            const update = model.update;
            model.update = function () {
                const {ids, values} = this.parameters;
                if (values[ids.indexOf('ParamArmLB01')] < -12) pet.dataset.companionWave = 'true';
                return update.call(this);
            };
        }''')
        app.state.companion.last = {'id': 1, 'at': time.monotonic(), 'motion': 'wave', 'message': '窗边的花又冒出了一片叶子。'}
        playwright_api.expect(page.locator('#pet-utterance')).to_have_text('窗边的花又冒出了一片叶子。')
        playwright_api.expect(pet).to_have_attribute('data-companion-wave', 'true', timeout=8000)
        assert changes == [True]
        page.keyboard.press('Escape')
        playwright_api.expect(page.locator('.topbar')).to_be_visible()
        page.locator('[data-view="settings"]').click()
        with page.expect_response(lambda response: response.url.endswith('/api/window/desktop-pet')
                                  and response.request.post_data_json.get('size') == 'large'):
            page.locator('#desktop-pet-size').select_option('large')
        playwright_api.expect(page.locator('#desktop-pet-size')).to_have_value('large')
        assert changes == [True, False, 'large']
        assert app.state.pet_preferences.size == 'large'


def test_room_command_requires_mouse_grant_and_tracks_confirmation(room_page, browser_app):
    page = room_page
    _, app = browser_app
    calls = []

    async def plan(text, snapshot, provider, transport=None):
        calls.append((text, provider))
        return {'action': 'click', 'x': 30, 'y': 40, 'scroll': 0, 'message': '定位到测试入口',
                'width': snapshot['width'], 'height': snapshot['height']}

    app.state.mouse_planner.plan = plan
    app.state.desktop.wait_for_windows_desktop = lambda: True
    page.keyboard.press('Control+j')
    dialog = page.locator('#command-dialog')
    playwright_api.expect(dialog).to_be_visible()
    page.locator('#command-desktop').click()
    playwright_api.expect(page.locator('#command-prompt')).to_have_value('回到桌面')
    playwright_api.expect(page.locator('#command-send')).to_be_disabled()
    assert not calls and not app.state.memory.sessions()
    page.locator('#command-mouse-control').click()
    playwright_api.expect(page.locator('#command-send')).to_be_enabled()
    page.locator('#command-prompt').dispatch_event('keydown', {'key': 'Enter', 'isComposing': True, 'bubbles': True})
    playwright_api.expect(dialog).to_be_visible()
    page.locator('#command-form').evaluate('(form) => { form.requestSubmit(); form.requestSubmit(); }')
    playwright_api.expect(dialog).to_be_hidden()
    playwright_api.expect(page.locator('#view-home')).to_be_visible()
    playwright_api.expect(page.locator('#room-command-state')).to_have_text('待确认')
    assert calls == [('回到桌面', 'api')] and not app.state.desktop.driver.clicks
    playwright_api.expect(page.locator('#command-send')).to_be_hidden()
    page.locator('#messages').evaluate('(messages) => messages.replaceChildren()')
    page.locator('#room-command-history').click()
    playwright_api.expect(page.locator('#action-dialog')).to_be_visible()
    page.locator('#approve-action').click()
    playwright_api.expect(page.locator('#messages')).to_contain_text('Windows 已确认桌面在前台')
    page.locator('#brand-home').click()
    playwright_api.expect(page.locator('#room-command-state')).to_have_text('已完成')
    playwright_api.expect(page.locator('#room-command-tool')).to_contain_text('鼠标操作')
    assert app.state.desktop.driver.clicks == [(30, 40, 'left')]
    assert not app.state.model_requests and len(app.state.memory.sessions()) == 1


def test_goal_question_surfaces_in_room_and_reply_preserves_a_draft(room_page, browser_app):
    page = room_page
    _, app = browser_app
    app.state.presentation = 'desktop'
    app.state.native_window_open = True
    app.state.autonomy_planner.available = lambda: (True, 'fixture')

    async def plan(goal, event):
        return {'kind': 'ask', 'message': '你想先检查语音还是窗口？', 'step': None}

    app.state.autonomy.planner = plan
    page.reload()
    page.locator('#room-chat').click()
    page.locator('#prompt').fill('先检查语音。')
    page.locator('#brand-home').click()
    page.locator('#room-command').click()
    page.locator('#command-autonomy').click()
    page.get_by_role('switch', name='开启本机主动决策').check()
    page.locator('#autonomy-goal').fill('核对 Windows 测试步骤')
    page.locator('#autonomy-criteria').fill('确认检查顺序')
    page.locator('#autonomy-goal-save').click()
    playwright_api.expect(page.locator('#autonomy-result')).to_contain_text('你想先检查语音还是窗口？')
    page.locator('#brand-home').click()
    notice = page.locator('#assistant-notices [data-source="autonomy"]')
    playwright_api.expect(notice).to_contain_text('你想先检查语音还是窗口？')
    notice.get_by_role('button', name='回应提问').click()
    playwright_api.expect(page.locator('#prompt')).to_have_value('先检查语音。')
    playwright_api.expect(page.locator('#notice-reply')).to_contain_text('你想先检查语音还是窗口？')
    assert not app.state.model_requests
    page.locator('#prompt').press('Enter')
    playwright_api.expect(page.locator('#notice-reply')).to_be_hidden()
    request = json.loads(app.state.model_requests[-1].content)
    assert not request.get('tools') and '你想先检查语音还是窗口？' in request['messages'][0]['content']


def test_live2d_pet_draws_and_reacts_offline_with_no_chat_request(browser_app):
    _, app = browser_app
    with browser_room(browser_app, software_webgl=True) as page:
        pet = page.locator('#pet-character')
        playwright_api.expect(pet).to_have_attribute('data-animated', 'true')
        playwright_api.expect(pet.locator('canvas')).to_be_visible()
        assert pet.locator('canvas').evaluate('(canvas) => Math.abs(canvas.width / canvas.height - 0.8) < 0.02')
        page.evaluate('''() => {
            const observed = document.querySelector('#pet-character').dataset;
            const model = Live2DCubismCore.Model.prototype;
            const update = model.update;
            model.update = function () {
                const { ids, values } = this.parameters;
                const value = (id) => values[ids.indexOf(id)];
                if (value('ParamAngleX') < -6) observed.testGaze = 'left';
                if (value('ParamEyeLOpen') < 0.5) observed.testBlink = 'closed';
                if (Math.abs(value('ParamBodyAngleZ')) > 1) observed.testIdle = 'active';
                if (Math.abs(value('ParamArmLB01')) > 12) observed.testHat = 'raised';
                if (value('ParamArmLA01') > 8 && value('ParamArmRA01') > 8) observed.testArms = 'open';
                if (Math.abs(value('ParamBodyAngleZ')) > 7) observed.testSway = 'active';
                if (value('ParamWandInk') > 0.5) observed.testMagic = 'active';
                if (value('ParamSphereOn') > 0.5) observed.testOrb = 'active';
                if (value('ParamWandInkColorRainbow') > 5 && value('ParamWandInk') > 0.2) observed.testRainbow = 'active';
                if (value('ParamRabbitLight') > 0.5) observed.testRabbit = 'active';
                if (value('ParamA') > 0.06 && value('ParamEyeLSmile') === 0) observed.testMouth = 'speaking';
                if (value('ParamAngleX') === 0 && value('ParamEyeLOpen') === 1 && value('ParamBreath') === 0.25
                    && value('ParamWandInk') === 0) {
                    observed.testMotion = 'reduced';
                }
                return update.call(this);
            };
        }''')
        page.context.set_offline(True)
        pet.hover(position={'x': 55, 'y': 170})
        playwright_api.expect(pet).to_have_attribute('data-test-gaze', 'left')
        playwright_api.expect(pet).to_have_attribute('data-test-blink', 'closed')
        page.locator('#room-stage').evaluate("(room) => room.dataset.speaking = 'true'")
        playwright_api.expect(pet).to_have_attribute('data-test-mouth', 'speaking')
        page.locator('#room-stage').evaluate("(room) => room.dataset.speaking = 'false'")
        page.mouse.move(0, 0)
        playwright_api.expect(pet).to_have_attribute('data-test-idle', 'active', timeout=15000)
        playwright_api.expect(pet).to_have_attribute('data-test-orb', 'active', timeout=18000)
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('嗨。')
        playwright_api.expect(pet).to_have_attribute('data-test-hat', 'raised')
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('我在。')
        playwright_api.expect(pet).to_have_attribute('data-test-arms', 'open')
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('嗯？')
        playwright_api.expect(pet).to_have_attribute('data-test-sway', 'active')
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('送你一颗心。')
        playwright_api.expect(pet).to_have_attribute('data-test-magic', 'active')
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('彩虹爱心！')
        playwright_api.expect(pet).to_have_attribute('data-test-rainbow', 'active', timeout=10000)
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('兔兔魔法！')
        playwright_api.expect(pet).to_have_attribute('data-test-rabbit', 'active', timeout=10000)
        page.emulate_media(reduced_motion='reduce')
        playwright_api.expect(pet).to_have_attribute('data-test-motion', 'reduced')
        playwright_api.expect(page.locator('#pet-hint')).to_have_text('点击打招呼')
        page.emulate_media(reduced_motion='no-preference')
        playwright_api.expect(page.locator('#pet-hint')).to_have_text('点击换个动作')
        page.context.set_offline(False)
        page.route('**/static/pet/mao/Mao.moc3', lambda route: route.abort())
        page.reload()
        playwright_api.expect(pet).to_have_attribute('data-animated', 'false')
        playwright_api.expect(pet.locator('img')).to_be_visible()
        pet.press('Enter')
        playwright_api.expect(page.locator('#pet-reaction')).to_have_text('嗨。')
        assert not app.state.model_requests


def test_room_voice_uses_confirmed_microphone_state_and_existing_permission_prompt(room_page):
    page = room_page
    calls = []
    info = {'available': True, 'running': False, 'phase': 'off', 'message': '麦克风未开启'}
    page.route('**/api/voice', lambda req: req.fulfill(json=info))

    def start(req):
        calls.append(req.request.post_data_json)
        info.update(running=True, phase='listening')
        req.fulfill(json=info)

    def stop(req):
        calls.append('stop')
        info.update(running=False, phase='off')
        req.fulfill(json={'stopped': True})

    page.route('**/api/voice/start', start)
    page.route('**/api/voice/stop', stop)
    page.reload()
    action = page.locator('#room-voice-action')
    playwright_api.expect(action).to_have_text('开启语音')
    assert calls == []
    page.once('dialog', lambda dialog: dialog.dismiss())
    action.click()
    assert calls == []
    page.once('dialog', lambda dialog: dialog.accept())
    action.click()
    playwright_api.expect(page.locator('#room-voice-status')).to_have_text('正在监听')
    playwright_api.expect(action).to_have_text('停止监听')
    action.click()
    playwright_api.expect(page.locator('#room-voice-status')).to_have_text('麦克风未开启')
    assert calls == [{'confirm': True}, 'stop']


def test_room_microphone_feedback_follows_local_detection_and_clears_after_stop(room_page, browser_app):
    page = room_page
    _, app = browser_app
    calls = []
    capture = {'device': {'name': 'USB 麦克风', 'host': 'WASAPI', 'sample_rate': 48000, 'channels': 2}, 'frames': 0}
    info = {'available': True, 'running': False, 'phase': 'off', 'message': '麦克风未开启',
            'min_level_dbfs': -42, 'endpoint_ms': 700}
    page.route('**/api/voice', lambda route: route.fulfill(json=info))

    def start(route):
        calls.append(route.request.post_data_json)
        info.update(running=True, phase='listening', diagnostic=True, capture=capture)
        route.fulfill(json=info)

    def stop(route):
        calls.append('stop')
        info.update(running=False, phase='off')
        route.fulfill(json={'stopped': True})

    page.route('**/api/voice/start', start)
    page.route('**/api/voice/stop', stop)
    page.reload()
    meter = page.locator('#room-mic-meter')
    transcript = page.locator('#room-transcript')
    playwright_api.expect(meter).to_be_hidden()
    page.get_by_role('button', name='本地检测麦克风').click()
    playwright_api.expect(page.locator('#room-voice-status')).to_have_text('麦克风检测中')
    playwright_api.expect(page.locator('#room-mic-device')).to_have_text('USB 麦克风 · WASAPI · 48000 Hz / 2 声道')
    playwright_api.expect(page.locator('#room-mic-note')).to_have_text('等待有效音频')
    playwright_api.expect(meter).to_be_hidden()

    capture.update(frames=8, level_dbfs=-54.2)
    playwright_api.expect(page.locator('#room-mic-note')).to_have_text('低于近讲门槛')
    capture.update(frames=12, level_dbfs=-23.4, partial='夏鱼洛，打开 <E 盘>')
    playwright_api.expect(meter).to_be_visible(timeout=2000)
    playwright_api.expect(meter).to_have_js_property('value', -23.4)
    playwright_api.expect(page.locator('#room-mic-dbfs')).to_have_text('-23.4 dBFS')
    playwright_api.expect(transcript).to_have_text('夏鱼洛，打开 <E 盘>')
    playwright_api.expect(page.locator('#room-transcript-label')).to_have_text('临时转写')

    info['phase'] = 'speaking'
    capture['last_text'] = '夏鱼洛，打开 E 盘'
    playwright_api.expect(meter).to_be_hidden()
    playwright_api.expect(page.locator('#room-mic-note')).to_have_text('收音已暂停')
    playwright_api.expect(page.locator('#room-transcript-label')).to_have_text('最近转写')
    playwright_api.expect(transcript).to_have_text('夏鱼洛，打开 E 盘')

    page.locator('#room-voice-action').click()
    playwright_api.expect(page.locator('#room-transcription')).to_be_hidden()
    playwright_api.expect(transcript).to_have_text('')
    playwright_api.expect(page.locator('#room-mic-device')).to_be_hidden()
    playwright_api.expect(page.get_by_role('button', name='本地检测麦克风')).to_be_visible()
    assert calls == [{'confirm': True, 'diagnostic': True}, 'stop']
    assert not app.state.model_requests


def test_browser_streaming_memory_and_mobile_layout(page):
    page.locator('[data-view="memory"]').click()
    page.locator('#add-memory').click()
    page.locator('#memory-tier').select_option('permanent')
    page.locator('#memory-content').fill('喜欢简洁的中文回答')
    page.locator('#memory-form button[type="submit"]').click()
    playwright_api.expect(page.locator('#memory-list')).to_contain_text('喜欢简洁的中文回答')
    page.locator('[data-view="chat"]').click()
    page.locator('#prompt').fill('你好')
    page.locator('#send').click()
    body = page.locator('.message.assistant .message-body').last
    playwright_api.expect(body).to_have_text('你好')
    playwright_api.expect(body).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    playwright_api.expect(page.locator('#retrieval-note')).to_contain_text('1 条相关记忆')
    page.locator('[data-view="memory"]').click()
    temporary = page.locator('#memory-levels .level-card').filter(has_text='临时性记忆')
    playwright_api.expect(temporary.locator('em')).to_have_text('2')
    temporary.click()
    playwright_api.expect(page.locator('#memory-list')).to_contain_text('本次启动后所有会话')
    page.locator('[data-view="chat"]').click()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.set_viewport_size({'width': 390, 'height': 844})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    playwright_api.expect(page.locator('#prompt')).to_be_visible()


def test_browser_desktop_microphone_selection_and_live_diagnostics(page, browser_app):
    _, app = browser_app
    app.state.presentation = 'desktop'
    microphone = {'id': 'c' * 24, 'name': '测试 USB 麦克风', 'host': 'WASAPI', 'default': False, 'selectable': True}

    class Voice:
        selected, running, sensitivity = None, False, 'headset'
        endpoint_ms = 1800

        def inputs(self):
            return {'selected': self.selected, 'sensitivity': self.sensitivity, 'endpoint_ms': self.endpoint_ms,
                    'devices': [microphone]}

        def select_input(self, device, *, sensitivity=None, endpoint_ms=None):
            self.selected = device
            self.sensitivity = sensitivity
            self.endpoint_ms = endpoint_ms
            return {'selected': self.selected}

        def status(self):
            capture = {'device': {**microphone, 'sample_rate': 48000, 'channels': 2}, 'frames': 120,
                       'level_dbfs': -23.4, 'peak_dbfs': -10.2, 'partial': '夏鱼', 'last_text': '上一次的转写'}
            return {'available': True, 'running': self.running, 'min_level_dbfs': -34, 'endpoint_ms': self.endpoint_ms,
                    'capture': capture if self.running else {}, 'message': '检测中' if self.running else '待机'}

        def start(self, *, diagnostic):
            assert diagnostic and self.selected == microphone['id']
            assert self.sensitivity == 'strict'
            assert self.endpoint_ms == 3000
            self.running = True
            return self.status()

        def stop(self):
            self.running = False

    app.state.voice = Voice()
    pending = []

    def hold_initial_status(route):
        if not pending:
            pending.append(route)
        else:
            route.continue_()

    page.route('**/api/status*', hold_initial_status)
    with page.expect_request('**/api/status*'):
        page.reload()
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#voice-input')).to_be_disabled()
    pending[0].continue_()
    page.locator('#voice-input').select_option(microphone['id'])
    playwright_api.expect(page.locator('#voice-input')).to_be_enabled()
    page.locator('#voice-sensitivity').select_option('strict')
    playwright_api.expect(page.locator('#voice-sensitivity')).to_be_enabled()
    page.locator('#voice-endpoint').select_option('3000')
    playwright_api.expect(page.locator('#voice-endpoint')).to_be_enabled()
    page.locator('#voice-diagnose').click()
    playwright_api.expect(page.locator('#voice-active-input')).to_contain_text('48000 Hz / 2 声道')
    playwright_api.expect(page.locator('#voice-level')).to_have_text('-23.4 dBFS')
    playwright_api.expect(page.locator('#voice-threshold')).to_have_text('-34 dBFS · 句尾等待约 3.0 秒')
    playwright_api.expect(page.locator('#voice-partial')).to_have_text('夏鱼')
    playwright_api.expect(page.locator('#voice-input')).to_be_disabled()
    page.locator('#voice-stop').click()
    playwright_api.expect(page.locator('#voice-partial')).to_have_text('—')


def test_browser_shared_workspace_and_bound_confirmation(page, browser_app):
    _, app = browser_app
    workspace = app.state.codex.workspace_status()
    page.locator('[data-view="devices"]').click()
    playwright_api.expect(page.locator('#shared-workspace-name')).to_contain_text(workspace['name'])
    playwright_api.expect(page.locator('#shared-workspace-id')).to_contain_text(workspace['id'])
    playwright_api.expect(page.locator('#shared-workspace-policy')).to_contain_text('只读检查')
    page.locator('[data-view="chat"]').click()
    page.locator('#mode-toggle').click()
    page.locator('#prompt').fill('检查共享工作区')
    page.locator('#send').click()
    page.locator('.action-card button').click()
    playwright_api.expect(page.locator('#action-details')).to_contain_text(workspace['id'])
    playwright_api.expect(page.locator('#action-details')).to_contain_text('目录或权限改变后必须重新提交')


def test_browser_auto_mode_direct_chat_without_dialog(page, browser_app):
    _, app = browser_app
    dialogs = []
    page.on('dialog', lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    page.locator('[data-view="settings"]').click()
    page.locator('#approval-mode').select_option('auto')
    playwright_api.expect(page.locator('#automation-status')).to_contain_text('已授权默认同意')
    page.locator('#chat-provider').select_option('codex')
    playwright_api.expect(page.locator('#model-status')).to_contain_text('发送后直接调用')
    page.locator('[data-view="chat"]').click()
    page.locator('#prompt').fill('好久不见')
    page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_contain_text('chat fixture: 好久不见')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert page.locator('.action-card').count() == 0
    playwright_api.expect(page.locator('#action-dialog')).not_to_be_visible()
    assert not dialogs
    playwright_api.expect(page.locator('#action-dialog')).not_to_be_visible()
    page.locator('[data-view="settings"]').click()
    page.reload()
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#approval-mode')).to_have_value('auto')
    page.locator('#approval-mode').select_option('manual')
    playwright_api.expect(page.locator('#automation-status')).to_contain_text('当前逐次确认')


def test_browser_automatically_identifies_codex_login_on_open_without_model_request(page, browser_app):
    _, app = browser_app
    requests = []
    page.on('request', lambda request: requests.append(request.url))
    page.evaluate("localStorage.setItem('xiayuluo.chat-provider', 'codex')")
    page.reload()
    playwright_api.expect(page.locator('#model-status')).to_contain_text('ChatGPT 登录已识别')
    assert any(url.endswith('/api/codex/connect') for url in requests)
    assert not app.state.model_requests
    assert not app.state.memory.sessions()
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#codex-connection')).to_contain_text('实际回复为准')
    # Recheck uses a fresh CLI probe, not the successful startup cache.
    app.state.codex_chat.command_prefix = lambda: [sys.executable, str(Path(__file__).parent / 'fake_codex.py'), '--fixture-api-login']
    with page.expect_response('**/api/codex/connect?refresh=true'):
        page.locator('#connect-codex').click()
    playwright_api.expect(page.locator('#codex-connection')).to_contain_text('需要 ChatGPT 登录')
    playwright_api.expect(page.locator('#model-status')).to_contain_text('登录需处理')
    assert not app.state.model_requests and not app.state.memory.sessions()


def test_browser_legacy_mouse_task_still_requires_confirmation(page, browser_app):
    _, app = browser_app
    # Old pending tasks remain readable, without restoring the removed screenshot page.
    session = page.evaluate("post('/api/sessions')")['id']
    action = {'id': 'legacy-click', 'session_id': session, 'tool': 'desktop_click',
              'title': '桌面点击', 'arguments': {'x': 30, 'y': 40, 'button': 'left', 'screenshot_id': 'legacy-shot'}}
    page.route('**/api/actions', lambda route: route.fulfill(json=[action]))
    page.route('**/api/actions/legacy-click/approve', lambda route: route.fulfill(
        content_type='text/event-stream', body='data: {"type":"text","text":"旧请求已处理"}\n\ndata: {"type":"done"}\n\n'))
    page.locator('[data-view="tasks"]').click()
    page.locator('#pending-tasks button').click()
    playwright_api.expect(page.locator('#action-dialog')).to_be_visible()
    playwright_api.expect(page.locator('#action-details')).to_contain_text('legacy-shot')
    playwright_api.expect(page.locator('#action-details')).to_contain_text('(30, 40)')
    assert app.state.desktop.driver.clicks == []
    page.locator('#approve-action').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_contain_text('旧请求已处理')
    assert app.state.desktop.driver.clicks == []


def stub_mouse_control(page, *, enabled=False, available=True):
    """Test UI consent against a controlled server, without taking real screenshots."""
    control = {'enabled': enabled, 'available': available, 'reason': '', 'fail': False}
    calls = []

    def status_route(route):
        response = route.fetch()
        status = response.json()
        status['mouse_control'] = {key: value for key, value in control.items() if key != 'fail'}
        route.fulfill(response=response, json=status)

    def control_route(route):
        body = route.request.post_data_json
        calls.append(body)
        if control['fail']:
            return route.fulfill(status=503, json={'detail': '测试服务拒绝切换'})
        control['enabled'] = body['enabled']
        route.fulfill(json={key: value for key, value in control.items() if key != 'fail'})

    page.route('**/api/status*', status_route)
    page.route('**/api/mouse-control', control_route)
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', str(enabled).lower())
    playwright_api.expect(page.locator('#mouse-control-note')).not_to_contain_text('正在读取')
    return control, calls


def stub_chat(page):
    requests = []

    def chat_route(route):
        requests.append(route.request.post_data_json)
        route.fulfill(content_type='text/event-stream', body='data: {"type":"text","text":"已收到指令"}\n\ndata: {"type":"done"}\n\n')

    page.route('**/api/chat', chat_route)
    return requests


def test_browser_mouse_default_off_no_separate_screen_and_narrow_layout(page):
    _, calls = stub_mouse_control(page)
    requests = stub_chat(page)
    screenshots = []
    page.on('request', lambda request: screenshots.append(request.url) if '/api/desktop/' in request.url else None)
    switch = page.locator('#mouse-control')
    playwright_api.expect(switch).to_have_text('鼠标控制：关')
    assert page.locator('[data-view="desktop"], [data-open="desktop"], #view-desktop, #attach-screen, #capture-screen').count() == 0
    page.locator('#prompt').fill('你好，今天怎么样')
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert requests[-1]['mouse_control'] is False
    assert 'screenshot_id' not in requests[-1]
    assert not calls and not screenshots
    page.set_viewport_size({'width': 390, 'height': 844})
    playwright_api.expect(switch).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    enable_developer(page)
    playwright_api.expect(switch).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_browser_mouse_toggle_failure_uses_real_status(page):
    control, calls = stub_mouse_control(page)
    control['fail'] = True
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#toast')).to_contain_text('设置失败')
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'false')
    control['fail'] = False
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'true')
    control['fail'] = True
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control-note')).to_contain_text('仅明确的鼠标指令')
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'true')
    assert calls == [{'enabled': True}, {'enabled': True}, {'enabled': False}]


def test_browser_mouse_unavailable_cannot_enable(page):
    control, calls = stub_mouse_control(page, available=False)
    control['reason'] = '测试桌面驱动不可用'
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#mouse-control')).to_be_disabled()
    playwright_api.expect(page.locator('#mouse-control-note')).to_contain_text('测试桌面驱动不可用')
    assert not calls


def test_browser_mouse_on_chat_flag_but_not_programming(page):
    _, calls = stub_mouse_control(page)
    requests = stub_chat(page)
    dialogs = []
    page.on('dialog', lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_text('鼠标控制：开')
    playwright_api.expect(page.locator('#mouse-control-note')).to_contain_text('不是持续录屏')
    page.locator('#prompt').fill('点击屏幕右上角的关闭按钮')
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert requests[-1]['mouse_control'] is True
    assert 'screenshot_id' not in requests[-1]
    page.locator('[data-view="settings"]').click()
    page.locator('#chat-provider').select_option('codex')
    page.locator('[data-view="chat"]').click()
    page.locator('#prompt').fill('移动鼠标到屏幕中央')
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert requests[-1]['provider'] == 'codex' and requests[-1]['mouse_control'] is True
    page.locator('#mode-toggle').click()
    # An already-enabled switch can still be revoked while in programming mode.
    playwright_api.expect(page.locator('#mouse-control')).to_be_enabled()
    page.locator('#prompt').fill('检查项目')
    with page.expect_response('**/api/chat'):
        page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert requests[-1]['mode'] == 'codex' and requests[-1]['mouse_control'] is False
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'false')
    playwright_api.expect(page.locator('#mouse-control')).to_be_disabled()
    assert calls == [{'enabled': True}, {'enabled': False}] and not dialogs


def test_browser_mouse_busy_off_revokes_before_aborting(page):
    _, calls = stub_mouse_control(page)
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'true')
    # Keep a deterministic local stream open until AbortController cancels it.
    page.evaluate('''() => {
        const original = window.fetch;
        window.mouseTimeline = [];
        window.fetch = (path, options) => {
            if (path === '/api/chat') {
                window.mouseChatBody = JSON.parse(options.body);
                return Promise.resolve(new Response(new ReadableStream({start(controller) {
                    controller.enqueue(new TextEncoder().encode('data: {"type":"status","text":"等待"}\\n\\n'));
                    options.signal.addEventListener('abort', () => {
                        mouseTimeline.push('aborted');
                        controller.error(new DOMException('Stopped', 'AbortError'));
                    });
                }}), {headers: {'Content-Type': 'text/event-stream'}}));
            }
            if (path === '/api/mouse-control') return original(path, options).then(response => {
                if (response.ok && !JSON.parse(options.body).enabled) mouseTimeline.push('revoked');
                return response;
            });
            return original(path, options);
        };
    }''')
    page.locator('#prompt').fill('移动鼠标到屏幕中央')
    page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_visible()
    playwright_api.expect(page.locator('#mouse-control')).to_be_enabled()
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'false')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_contain_text('已停止')
    assert page.evaluate('window.mouseTimeline') == ['revoked', 'aborted']
    assert page.evaluate('window.mouseChatBody.mouse_control') is True
    assert calls == [{'enabled': True}, {'enabled': False}]


def test_browser_chat_mouse_end_to_end_single_native_action(page, browser_app):
    _, app = browser_app
    plans = []

    async def plan(message, snapshot, provider, transport=None):
        plans.append((message, provider))
        return {'action': 'click', 'x': 30, 'y': 40, 'scroll': 0,
                'width': snapshot['width'], 'height': snapshot['height'], 'message': '仅规划。'}

    app.state.mouse_planner.plan = plan
    page.evaluate("async () => { await post('/api/automation', {mode: 'auto'}); await refreshStatus(); }")
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'true')
    page.locator('#prompt').fill('请点击“设置”按钮')
    page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_contain_text('已执行左键点击 (30, 40)')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert app.state.desktop.driver.clicks == [(30, 40, 'left')]
    assert plans == [('请点击“设置”按钮', 'api')]
    assert not app.state.model_requests and not app.state.desktop.snapshots
    assert page.locator('.action-card, #view-desktop').count() == 0
    page.locator('#mouse-control').click()
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'false')


def test_browser_codex_confirmation_and_stop(page):
    page.locator('#mode-toggle').click()
    page.locator('#prompt').fill('slow')
    page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    page.locator('.action-card button').click()
    playwright_api.expect(page.locator('#action-details')).to_contain_text('read-only')
    page.locator('#approve-action').click()
    playwright_api.expect(page.locator('#stop')).to_be_visible()
    playwright_api.expect(page.locator('.message-label').last).to_contain_text('Codex 正在处理任务')
    page.locator('#stop').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    playwright_api.expect(page.locator('.message-body').last).to_contain_text('已停止')
    page.locator('#prompt').fill('restart')
    page.locator('#send').click()
    playwright_api.expect(page.locator('.action-card button').last).to_be_visible()


def test_browser_markdown_stream_history_and_sanitization(page):
    requests = []
    page.on('request', lambda request: requests.append(request.url))
    page.locator('#prompt').fill('展示排版测试 <img src="https://blocked.invalid/user.png">')
    page.locator('#send').click()
    body = page.locator('.message.assistant .message-body').last
    playwright_api.expect(body.locator('h2')).to_have_text('功能检查')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    playwright_api.expect(body.locator('strong')).to_have_text('流式')
    playwright_api.expect(body.locator('pre code')).to_have_text('print("<script>这只是代码</script>")')
    playwright_api.expect(body.locator('.markdown-table table')).to_be_visible()
    good_link = body.locator('a', has_text='正常链接')
    assert good_link.get_attribute('href') == 'https://github.com/markedjs/marked'
    assert good_link.get_attribute('target') == '_blank'
    assert 'noopener' in good_link.get_attribute('rel')
    assert body.locator('a', has_text='危险链接').get_attribute('href') is None
    assert body.locator('script,img,iframe,form,input,button,[onclick],[style],.sr-only').count() == 0
    assert page.evaluate('window.markdownExploit === undefined')
    assert not any('blocked.invalid' in request for request in requests)
    user = page.locator('.message.user .message-body').last
    assert user.locator('img').count() == 0
    assert '<img src=' in user.inner_text()
    page.set_viewport_size({'width': 390, 'height': 844})
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('.message.assistant .message-body h2')).to_have_text('功能检查')
    assert page.locator('.message.assistant .message-body img').count() == 0


def test_browser_missing_bundles_keeps_plain_text_chat(page):
    page.route('**/static/vendor/*.js', lambda route: route.abort())
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#model-status')).to_contain_text('已配置')
    page.locator('#prompt').fill('展示排版测试')
    page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    body = page.locator('.message.assistant .message-body').last
    playwright_api.expect(body).to_contain_text('## 功能检查')
    assert body.locator('h2,script,img').count() == 0
    assert page.evaluate('window.markdownExploit === undefined')


def exported_trace(page):
    with page.expect_download() as download:
        page.locator('#export-events').click()
    return json.loads(Path(download.value.path()).read_text(encoding='utf-8'))


def test_browser_developer_metrics_events_and_export(page):
    enable_developer(page)
    assert page.title() == '夏鱼洛 · 你的日常助手'
    playwright_api.expect(page.locator('.brand')).to_contain_text('夏鱼洛')
    playwright_api.expect(page.locator('#metric-state')).to_have_text('IDLE')
    page.locator('#prompt').fill('private-debug-message')
    page.locator('#send').click()
    playwright_api.expect(page.locator('#metric-state')).to_have_text('RUNNING')
    playwright_api.expect(page.locator('#metric-state')).to_have_text('DONE')
    playwright_api.expect(page.locator('#metric-events')).to_have_text('5')
    playwright_api.expect(page.locator('#metric-output')).to_have_text(str(len('你好，这是流式回复。')))
    assert page.locator('#metric-first').inner_text() != '—'
    assert page.locator('#metric-duration').inner_text() != '—'
    page.locator('[data-view="debug"]').click()
    page.locator('#event-filter').select_option('sse')
    playwright_api.expect(page.locator('.event-entry')).to_have_count(5)
    trace = exported_trace(page)
    assert trace['application'] == '夏鱼洛'
    assert trace['source'] == 'client-observed'
    assert len([event for event in trace['events'] if event['category'] == 'sse']) == 5
    serialized = json.dumps(trace, ensure_ascii=False)
    assert 'private-debug-message' not in serialized
    assert '[text omitted' in serialized
    page.locator('#clear-events').click()
    playwright_api.expect(page.locator('#export-events')).to_be_disabled()
    playwright_api.expect(page.locator('#event-list')).to_contain_text('暂无匹配事件')
    page.locator('#new-chat').click()
    playwright_api.expect(page.locator('#metric-state')).to_have_text('IDLE')
    playwright_api.expect(page.locator('#metric-first')).to_have_text('—')


def test_browser_trace_optin_redaction_and_scrubbing(page):
    enable_developer(page)
    page.locator('[data-view="debug"]').click()
    page.locator('#record-payload').check()
    page.locator('[data-view="chat"]').click()
    page.locator('#prompt').fill('user-visible-debug-marker')
    page.locator('#send').click()
    playwright_api.expect(page.locator('#metric-state')).to_have_text('DONE')
    page.locator('[data-view="debug"]').click()
    page.evaluate('''DebugConsole.record('tool', 'redaction fixture', {
        api_key: 'fixture-sensitive-key', token: 'fixture-sensitive-token',
        authorization: 'Bearer fixture-sensitive-auth', image: 'data:image/png;base64,fixture',
        arguments: {prompt: 'opted-in-tool-text'}
    })''')
    trace = exported_trace(page)
    serialized = json.dumps(trace)
    assert 'user-visible-debug-marker' in serialized
    assert 'opted-in-tool-text' in serialized
    assert 'fixture-sensitive' not in serialized
    assert 'data:image/' not in serialized
    page.locator('#record-payload').uncheck()
    scrubbed = json.dumps(exported_trace(page))
    assert 'user-visible-debug-marker' not in scrubbed
    assert 'opted-in-tool-text' not in scrubbed
    assert '[redacted]' in scrubbed
    assert '[image omitted]' in scrubbed


def test_browser_inspector_keyboard_and_narrow_screen(page):
    enable_developer(page)
    playwright_api.expect(page.locator('#inspector')).to_be_visible()
    page.locator('#tab-runtime').focus()
    page.keyboard.press('ArrowRight')
    playwright_api.expect(page.locator('#tab-context')).to_have_attribute('aria-selected', 'true')
    playwright_api.expect(page.locator('#memory-summary')).to_contain_text('永久记忆')
    page.set_viewport_size({'width': 390, 'height': 844})
    playwright_api.expect(page.locator('#inspector')).to_be_hidden()
    page.locator('#toggle-inspector').click()
    playwright_api.expect(page.locator('#inspector')).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.locator('#close-inspector').click()
    playwright_api.expect(page.locator('#inspector')).to_be_hidden()
    playwright_api.expect(page.locator('#toggle-inspector')).to_be_focused()


def enable_developer(page):
    page.locator('[data-view="settings"]').click()
    page.locator('#developer-mode').check()
    page.locator('[data-view="chat"]').click()


def test_browser_everyday_app_default_and_developer_switch(page):
    playwright_api.expect(page.locator('#welcome')).to_contain_text('你好，我是夏鱼洛')
    playwright_api.expect(page.locator('#inspector')).to_be_hidden()
    playwright_api.expect(page.locator('.run-metrics')).to_be_hidden()
    playwright_api.expect(page.locator('[data-view="debug"]')).to_be_hidden()
    playwright_api.expect(page.locator('#connection-hint')).to_be_hidden()
    page.locator('[data-view="plugins"]').click()
    playwright_api.expect(page.locator('.schema-details').first).to_be_hidden()
    enable_developer(page)
    playwright_api.expect(page.locator('.run-metrics')).to_be_visible()
    page.locator('[data-view="debug"]').click()
    page.locator('#record-payload').check()
    page.locator('[data-view="settings"]').click()
    page.locator('#developer-mode').uncheck()
    playwright_api.expect(page.locator('#record-payload')).not_to_be_checked()
    playwright_api.expect(page.locator('#inspector')).to_be_hidden()
    page.reload()
    playwright_api.expect(page.locator('#developer-mode')).not_to_be_checked()
    playwright_api.expect(page.locator('[data-view="debug"]')).to_be_hidden()


def test_browser_history_search_and_reply_copy(page):
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    page.locator('#prompt').fill('第一段日常聊天')
    page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    page.locator('.copy-message').last.click()
    playwright_api.expect(page.locator('#toast')).to_contain_text('回复已复制')
    assert page.evaluate('navigator.clipboard.readText()') == '你好，这是流式回复。'
    pending = []

    def hold_new_session(route):
        if route.request.method == 'POST':
            pending.append(route)
        else:
            route.continue_()

    page.route('**/api/sessions', hold_new_session)
    with page.expect_request(lambda request: request.url.endswith('/api/sessions') and request.method == 'POST'):
        page.locator('#new-chat').click()
    playwright_api.expect(page.locator('#send')).to_be_disabled()
    page.locator('#prompt').fill('第二段关于代码的聊天')
    page.locator('#prompt').press('Enter')
    playwright_api.expect(page.locator('#prompt')).to_have_value('第二段关于代码的聊天')
    pending[0].continue_()
    page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    page.locator('#session-search').fill('第一段')
    playwright_api.expect(page.locator('.session-row')).to_have_count(1)
    page.locator('.session-row > button').first.click()
    playwright_api.expect(page.locator('.message.user .message-body')).to_have_text('第一段日常聊天')
    page.locator('#session-search').fill('没有这种标题')
    playwright_api.expect(page.locator('#session-list')).to_contain_text('没有找到相关会话')
    page.locator('#session-search').fill('')
    playwright_api.expect(page.locator('.session-row')).to_have_count(2)


def test_browser_first_use_connection_hint(page):
    def unconfigured(route):
        response = route.fetch()
        status = response.json()
        status['model']['configured'] = False
        status['model']['api_configured'] = False
        status['model']['codex_chat_available'] = False
        status['model']['provider'] = 'api'
        route.fulfill(response=response, json=status)
    page.route('**/api/status*', unconfigured)
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#model-status')).to_have_text('API 待配置')
    page.locator('#connection-hint').click()
    playwright_api.expect(page.locator('#view-settings')).to_be_visible()
    playwright_api.expect(page.locator('#settings-status')).to_contain_text('尚未连接')
    page.locator('#connection-config-details > summary').click()
    playwright_api.expect(page.locator('#view-settings pre').last).to_contain_text('OPENAI_API_KEY=')


def test_browser_codex_chat_selector_confirmation_and_no_api(page, browser_app):
    _, app = browser_app
    page.locator('[data-view="settings"]').click()
    page.locator('#chat-provider').select_option('codex')
    playwright_api.expect(page.locator('#model-status')).to_contain_text('Codex')
    page.locator('[data-view="chat"]').click()
    page.locator('#prompt').fill('使用会员问答')
    page.locator('#send').click()
    button = page.locator('#messages .action-card button').last
    playwright_api.expect(button).to_be_visible()
    playwright_api.expect(page.locator('#download-update-note')).to_contain_text('不需要额外云服务器')
    assert not app.state.model_requests
    button.click()
    playwright_api.expect(page.locator('#action-description')).to_contain_text('ChatGPT 登录而非 API 密钥')
    page.locator('#approve-action').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_contain_text('chat fixture: 使用会员问答')
    assert not app.state.model_requests


def test_download_update_button_reports_missing_source_without_navigation(page):
    page.route('**/api/updates', lambda route: route.fulfill(status=409,
        json={'detail': '签名更新源尚未发布，无法下载更新；当前版本保留。'}))
    opened, installed = [], []
    page.context.on('page', lambda popup: opened.append(popup))
    page.route('**/api/updates/install', lambda route: installed.append(route.request))
    original = page.url
    page.locator('[data-view="settings"]').click()
    button = page.get_by_role('button', name='↓ GitHub 一键更新', exact=True)
    playwright_api.expect(button).to_be_visible()
    assert button.get_attribute('href') is None
    button.click()
    playwright_api.expect(page.locator('#update-status')).to_contain_text('当前版本保留')
    assert page.url == original
    assert not opened and not installed
    playwright_api.expect(page.locator('#install-update')).to_be_hidden()


@pytest.mark.parametrize('available,supported,expected', [(True, True, 1), (False, True, 0), (True, False, 0)])
def test_download_update_button_checks_then_installs_inside_app(page, available, supported, expected):
    page.evaluate("async () => { await post('/api/automation', {mode: 'auto'}); await refreshStatus(); }")
    page.route('**/api/updates', lambda route: route.fulfill(json={'available': available,
        'version': '9.0.0', 'current': '0.1.11', 'notes': '测试签名发布', 'install_supported': supported}))
    installed, opened = [], []

    def install(route):
        installed.append(route.request.post_data_json)
        route.fulfill(json={'restarting': True})

    page.route('**/api/updates/install', install)
    page.context.on('page', lambda popup: opened.append(popup))
    page.locator('[data-view="settings"]').click()
    page.locator('#download-update').click()
    if expected:
        playwright_api.expect(page.locator('#update-status')).to_contain_text('正在重启安装')
    elif available:
        playwright_api.expect(page.locator('#update-status')).to_contain_text('源码版')
    else:
        playwright_api.expect(page.locator('#update-status')).to_contain_text('暂无更高版本')
    assert len(installed) == expected and not opened
    if expected:
        assert installed == [{'confirm': True}]


def attach_speech(page, app):
    from test_speech_api import SpeechStub
    native = SpeechStub()
    app.state.speech = native
    page.evaluate('refreshSpeech()')
    playwright_api.expect(page.locator('#reply-speech')).to_have_text('朗读：开')
    return native


def test_desktop_xiaoyi_selection_discloses_text_and_requires_enable_before_preview(browser_app):
    from assistant.azure_speech import AZURE_VOICE_ID, AZURE_VOICE_NAME
    from test_speech_api import SpeechStub

    class Speech(SpeechStub):
        def __init__(self):
            super().__init__()
            self.enabled = False
            self.consents = []

        def status(self):
            return {**super().status(), 'voice_name': AZURE_VOICE_NAME if self.consents else '系统中文声音',
                    'voices': [{'id': 'system-zh', 'name': '系统中文声音'}, {'id': AZURE_VOICE_ID, 'name': AZURE_VOICE_NAME}],
                    'azure_speech': {'voice_id': AZURE_VOICE_ID, 'ready': True, 'message': '已读取 Azure Speech 配置。'}}

        def configure(self, enabled, voice_id=None, *, rate=None, volume=None, confirm_azure=False):
            assert enabled and confirm_azure and voice_id == AZURE_VOICE_ID
            self.consents.append(voice_id)
            self.enabled, self.voice_id = enabled, voice_id
            self.generation += 1

    _, app = browser_app
    native = Speech()
    app.state.presentation = 'desktop'
    app.state.native_window_open = True
    app.state.greeting_claimed = True
    app.state.speech = native
    with browser_room(browser_app) as page:
        page.locator('[data-view="settings"]').click()
        page.locator('#speech-profile-details summary').click()
        playwright_api.expect(page.locator('#speech-azure')).to_contain_text('发送给微软')
        page.locator('#speech-voice').select_option(AZURE_VOICE_ID)
        playwright_api.expect(page.locator('#speech-profile-preview')).to_be_disabled()
        playwright_api.expect(page.locator('#speech-profile-save')).to_have_text('启用微软晓伊')
        assert not native.consents and not native.calls
        page.locator('#speech-profile-save').click()
        playwright_api.expect(page.locator('#speech-profile-preview')).to_be_enabled()
        assert native.consents == [AZURE_VOICE_ID] and not native.calls
        page.locator('#speech-profile-preview').click()
        playwright_api.expect(page.locator('#speech-profile-stop')).to_be_enabled()
        assert len(native.calls) == 1 and native.calls[0][0].startswith('你好，我是夏鱼洛。')


def test_reply_speech_automatically_reads_new_answer_without_microphone_and_not_history(page, browser_app):
    _, app = browser_app
    native = attach_speech(page, app)
    page.locator('#prompt').fill('你好')
    page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    playwright_api.expect(page.locator('#stop-speaking')).to_be_visible()
    assert native.calls and len(native.calls) == 1
    assert native.calls[0][0] == '你好，这是流式回复。'
    assert app.state.voice is None
    page.evaluate('syncViews()')
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#reply-speech')).to_have_text('朗读：开')
    playwright_api.expect(page.locator('#messages')).to_contain_text('你好，这是流式回复。')
    assert len(native.calls) == 1


def test_desktop_room_shows_playback_failure_and_can_preview_without_auto_reading(browser_app):
    from test_speech_api import SpeechStub

    class Speech(SpeechStub):
        output_id = None

        def status(self):
            return {**super().status(), 'voice_name': 'Microsoft Zira Desktop', 'chinese_fallback': '夏鱼洛 · 清亮普通话',
                    'output_error': '' if self.output_id else 'Windows 没有可用的默认音频输出。'}

        def outputs(self):
            return {'selected': self.output_id, 'items': [{'id': 'c' * 24, 'name': '我的耳机',
                'host': 'Windows WASAPI', 'default': False, 'selectable': True}]}

        def configure_output(self, device):
            self.output_id = device
            return self.stop()

    _, app = browser_app
    native = Speech()
    native.enabled = False
    app.state.presentation = 'desktop'
    app.state.native_window_open = True
    app.state.greeting_claimed = True
    app.state.speech = native
    with browser_room(browser_app) as page:
        playwright_api.expect(page.locator('#room-speech-issue')).to_have_text('Windows 没有可用的默认音频输出。')
        page.get_by_role('button', name='试听声音').click()
        playwright_api.expect(page.locator('#room-stop-speaking')).to_be_visible()
        assert native.calls == [('你好，我是夏鱼洛。你说完，我就接着回答。', 'preview', 0)]
        assert not native.enabled
        page.locator('[data-view="settings"]').click()
        page.locator('#speech-device').select_option('c' * 24)
        playwright_api.expect(page.locator('#speech-device')).to_be_enabled()
        assert native.output_id == 'c' * 24
        playwright_api.expect(page.locator('#speech-device')).to_have_value('c' * 24)
        playwright_api.expect(page.locator('#speech-profile-status')).to_contain_text('中文使用 夏鱼洛 · 清亮普通话')
        page.get_by_role('button', name='测试播放设备').click()
        playwright_api.expect(page.locator('#speech-profile-stop')).to_be_enabled()
        assert native.calls[-1] == ('播放设备测试', 'output-test', native.generation)
        assert not native.enabled


def test_reply_speech_stop_and_switch_are_independent_of_microphone(page, browser_app):
    _, app = browser_app
    native = attach_speech(page, app)
    native.speaking = True
    page.evaluate('refreshSpeech()')
    page.locator('#stop-speaking').click()
    playwright_api.expect(page.locator('#stop-speaking')).to_be_hidden()
    assert not native.speaking and native.enabled
    page.locator('#reply-speech').click()
    playwright_api.expect(page.locator('#reply-speech')).to_have_attribute('aria-pressed', 'false')
    page.locator('#prompt').fill('静音问题')
    page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert not native.calls and not native.enabled and app.state.voice is None
    page.locator('[data-view="settings"]').click()
    page.locator('#reply-speech-setting').click()
    playwright_api.expect(page.locator('#reply-speech-setting')).to_be_checked()
    assert native.enabled


@pytest.mark.parametrize('kind', ['incomplete', 'error', 'pending'])
def test_reply_speech_never_reads_unsuccessful_or_pending_replies(page, browser_app, kind):
    _, app = browser_app
    native = attach_speech(page, app)
    packets = [{'type': 'text', 'text': '未完成的内容'}]
    if kind == 'error': packets.append({'type': 'error', 'message': '本轮失败'})
    if kind == 'pending':
        packets.extend([{'type': 'action', 'action': {'id': 'fixture', 'tool': 'remember',
            'title': '保存记忆', 'arguments': {'tier': 'second', 'kind': 'fact', 'content': '测试'}}}, {'type': 'done'}])
    page.route('**/api/chat', lambda route: route.fulfill(content_type='text/event-stream',
        body=''.join('data: ' + json.dumps(item) + '\n\n' for item in packets)))
    page.locator('#prompt').fill('测试停止或待确认')
    page.locator('#send').click()
    if kind == 'pending':
        playwright_api.expect(page.locator('.action-card')).to_be_visible()
    else:
        playwright_api.expect(page.locator('.message.assistant.error')).to_be_visible()
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert native.calls == []


def test_reply_speech_failure_preserves_successful_text_and_session_switch_stops_audio(page, browser_app):
    _, app = browser_app
    native = attach_speech(page, app)
    native.fail = RuntimeError('private driver error')
    refreshes = []
    hold_refresh = True

    def hold_session_refresh(route):
        if hold_refresh and route.request.method == 'GET':
            refreshes.append(route)
        else:
            route.continue_()

    page.route('**/api/sessions', hold_session_refresh)
    page.locator('#prompt').fill('朗读失败仍然显示回复')
    with page.expect_request(lambda request: request.method == 'GET' and request.url.endswith('/api/sessions')):
        page.locator('#send').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    assert page.locator('.message.assistant.error').count() == 0
    playwright_api.expect(page.locator('#toast')).to_contain_text('文字回复已完成')
    new_chat = page.locator('#new-chat')
    playwright_api.expect(new_chat).to_be_disabled()
    assert refreshes
    hold_refresh = False
    for refresh in refreshes:
        refresh.continue_()
    playwright_api.expect(new_chat).to_be_enabled()
    native.speaking = True
    previous = native.generation
    new_chat.click()
    playwright_api.expect(page.locator('#welcome')).to_be_visible()
    assert not native.speaking and native.generation > previous


def test_reply_speech_off_then_on_during_generation_never_reads_old_reply(page, browser_app):
    _, app = browser_app
    native = attach_speech(page, app)
    # Hold the chat request after it has captured its speech generation.
    # The toggles must finish before the current answer can finish streaming.
    pending = []
    page.route('**/api/chat', lambda route: pending.append(route))
    page.locator('#prompt').fill('回复时关闭再开启声音')
    with page.expect_request('**/api/chat'):
        page.locator('#send').click()
    playwright_api.expect(page.locator('#stop')).to_be_visible()
    page.locator('#reply-speech').click()
    playwright_api.expect(page.locator('#reply-speech')).to_have_attribute('aria-pressed', 'false')
    page.locator('#reply-speech').click()
    playwright_api.expect(page.locator('#reply-speech')).to_have_attribute('aria-pressed', 'true')
    assert len(pending) == 1
    pending[0].continue_()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('你好，这是流式回复。')
    playwright_api.expect(page.locator('#stop')).to_be_hidden()
    assert native.enabled and not native.calls


def test_startup_history_restore_does_not_override_user_navigation(page, browser_app):
    _, app = browser_app
    session = page.evaluate("post('/api/sessions')")['id']
    app.state.memory.append(session, 'user', '之前的对话')
    app.state.memory.append(session, 'assistant', '只恢复文字，不抢走当前页面。')
    held = []
    page.route(f'**/api/sessions/{session}', lambda route: held.append((route, route.fetch())))
    with page.expect_request(f'**/api/sessions/{session}'):
        page.reload()
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#view-settings')).to_be_visible()
    assert held
    route, response = held[0]
    route.fulfill(response=response)
    playwright_api.expect(page.locator('#messages')).to_contain_text('只恢复文字')
    playwright_api.expect(page.locator('#view-settings')).to_be_visible()


def test_private_source_mode_never_auto_checks_or_imports_updates(page):
    requests = []
    page.on('request', lambda request: requests.append(request.url))
    page.reload()
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#import-update')).to_be_disabled()
    playwright_api.expect(page.locator('#update-status')).to_contain_text('GitHub Releases')
    assert not any(url.endswith('/api/updates') or url.endswith('/api/updates/import') for url in requests)


@pytest.mark.parametrize('outcome', ['cancel', 'error', 'restart'])
def test_private_native_import_button_reports_real_outcome_without_client_paths(page, outcome):
    requests = []
    def native_status(route):
        response = route.fetch()
        status = response.json()
        status['runtime']['update_supported'] = True
        status['automation']['mode'] = 'auto'
        route.fulfill(response=response, json=status)
    def imported(route):
        requests.append(route.request.post_data_json)
        if outcome == 'error':
            route.fulfill(status=409, json={'detail': '签名无效，原版保留。'})
        else:
            route.fulfill(json={'restarting': outcome == 'restart', 'cancelled': outcome == 'cancel'})
    page.route('**/api/status*', native_status)
    page.route('**/api/updates', lambda route: route.fulfill(json={'available': False, 'current': '0.1.9',
        'version': '0.1.9', 'notes': '', 'install_supported': True}))
    page.route('**/api/updates/import', imported)
    with page.expect_response('**/api/updates'):
        page.reload()
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#import-update')).to_be_enabled()
    playwright_api.expect(page.locator('#check-update')).to_be_enabled()
    page.locator('#update-details > summary').click()
    page.locator('#import-update').click()
    expected = {'cancel': '已取消', 'error': '签名无效', 'restart': '正在重启更新'}[outcome]
    playwright_api.expect(page.locator('#update-status')).to_contain_text(expected)
    assert requests == [{'confirm': True}]


@pytest.mark.parametrize('outcome', ['new', 'current', 'unpublished'])
def test_native_startup_checks_updates_without_automatically_installing(page, outcome):
    requests = []
    def native_status(route):
        response = route.fetch()
        status = response.json()
        status['runtime']['update_supported'] = True
        route.fulfill(response=response, json=status)
    def check(route):
        requests.append(route.request.method)
        if outcome == 'unpublished':
            route.fulfill(status=409, json={'detail': '更新源尚未发布'})
        else:
            route.fulfill(json={'available': outcome == 'new', 'version': '0.2.0' if outcome == 'new' else '0.1.9',
                                'current': '0.1.9', 'notes': '修复测试', 'install_supported': True})
    page.route('**/api/status*', native_status)
    page.route('**/api/updates', check)
    with page.expect_response('**/api/updates'):
        page.reload()
    badge = page.locator('#update-available')
    if outcome == 'new':
        playwright_api.expect(badge).to_be_visible()
        badge.click()
        playwright_api.expect(page.locator('#install-update')).to_be_visible()
        playwright_api.expect(page.locator('#update-status')).to_contain_text('GitHub 已发布 0.2.0')
    else:
        playwright_api.expect(badge).to_be_hidden()
        page.locator('[data-view="settings"]').click()
        expected = '暂无更高版本' if outcome == 'current' else '更新源尚未发布'
        playwright_api.expect(page.locator('#update-status')).to_contain_text(expected)
    assert requests == ['GET']


def test_voice_opt_in_start_stop_controls(page):
    requests = []
    running = [False]
    def voice_status(route):
        route.fulfill(content_type='application/json', body=json.dumps({'available': True,
            'running': running[0], 'message': '正在本地监听' if running[0] else '语音未开启'}))
    def voice_start(route):
        requests.append(route.request.post_data_json)
        running[0] = True
        route.fulfill(content_type='application/json', body='{}')
    def voice_stop(route):
        running[0] = False
        route.fulfill(content_type='application/json', body='{"stopped":true}')
    page.route('**/api/voice', voice_status)
    page.route('**/api/voice/start', voice_start)
    page.route('**/api/voice/stop', voice_stop)
    page.locator('[data-view="settings"]').click()
    start = page.locator('#voice-start')
    playwright_api.expect(start).to_be_enabled(timeout=6000)
    page.once('dialog', lambda dialog: dialog.dismiss())
    start.click()
    assert not requests
    page.once('dialog', lambda dialog: dialog.accept())
    start.click()
    playwright_api.expect(page.locator('#voice-status')).to_contain_text('正在本地监听')
    assert requests == [{'confirm': True}]
    playwright_api.expect(page.locator('#voice-indicator')).to_have_attribute('aria-label', '停止监听：正在本地监听')
    page.locator('[data-view="chat"]').click()
    page.locator('#voice-indicator').click()  # Global stop works outside Settings too.
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#voice-status')).to_contain_text('语音未开启')


def test_browser_devices_and_remote_task_confirmation(page, browser_app):
    _, app = browser_app
    page.locator('[data-view="devices"]').click()
    playwright_api.expect(page.locator('#invite-device')).to_be_disabled()
    playwright_api.expect(page.locator('#mobile-setup-note')).to_contain_text('MOBILE_ENABLED=true')
    session = app.state.memory.create_session()
    app.state.actions.propose('remember', {'tier': 'permanent', 'content': '从其他客户端提出的记忆'}, session['id'])
    page.locator('[data-view="tasks"]').click()
    playwright_api.expect(page.locator('#pending-tasks')).to_contain_text('从其他客户端提出的记忆')
    page.locator('#pending-tasks button').click()
    playwright_api.expect(page.locator('#action-dialog')).to_be_visible()
    assert app.state.memory.stats()['permanent'] == 0
    page.locator('#approve-action').click()
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_contain_text('已保存')
    assert app.state.memory.stats()['permanent'] == 1


def test_browser_polls_shared_history_without_page_reload(page, browser_app):
    _, app = browser_app
    session = app.state.memory.create_session()
    app.state.memory.append(session['id'], 'user', '手机上的同一段对话')
    button = page.locator('.session-row > button').filter(has_text='手机上的同一段对话')
    playwright_api.expect(button).to_be_visible(timeout=8000)
    button.click()
    app.state.memory.append(session['id'], 'assistant', '电脑与开发者模式也能继续查看')
    playwright_api.expect(page.locator('.message.assistant .message-body').last).to_have_text('电脑与开发者模式也能继续查看', timeout=8000)


def stub_proactive(page):
    control = {'available': True, 'enabled': False, 'generation': 0, 'cursor': 0,
               'provider': 'codex', 'phase': 'off', 'message': '观察已关闭。', 'reason': '',
               'interval_seconds': 120, 'probability': .3, 'cooldown_seconds': 600,
               'max_analyses_per_hour': 3, 'fail': False}
    calls, polls, items = [], [], []

    def public():
        return {key: value for key, value in control.items() if key != 'fail'}

    def status(route):
        if route.request.method == 'POST':
            body = route.request.post_data_json
            calls.append(body)
            if control['fail']:
                return route.fulfill(status=503, json={'detail': '测试观察器拒绝更改'})
            control['generation'] += 1
            control['enabled'] = body['enabled']
            control['phase'] = 'waiting' if body['enabled'] else 'off'
            control['message'] = '等待下一次概率观察。' if body['enabled'] else '观察已关闭。'
            if body.get('provider'):
                control['provider'] = 'codex' if body['provider'] == 'auto' else body['provider']
        route.fulfill(json=public())

    def events(route):
        polls.append(route.request.url)
        route.fulfill(json={'events': list(items), 'cursor': control['cursor']})

    page.route('**/api/proactive', status)
    page.route('**/api/proactive/events?*', events)
    page.route('**/api/greeting', lambda route: route.fulfill(json={'greeting': None, 'pending': False}))
    page.reload()
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_text('主动建议：关')
    playwright_api.expect(page.locator('#model-status')).to_contain_text('已配置')
    return control, calls, polls, items


def test_browser_proactive_is_opt_in_independent_and_explains_privacy(page, browser_app):
    _, app = browser_app
    control, calls, polls, items = stub_proactive(page)
    page.evaluate('async () => { await pollProactive(); await pollProactive(); }')
    assert not calls and not polls and not items
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    playwright_api.expect(page.locator('#mouse-control')).to_have_attribute('aria-pressed', 'false')
    playwright_api.expect(page.locator('#proactive-note')).to_contain_text('不按固定时间发言')
    playwright_api.expect(page.locator('#proactive-note')).to_contain_text('你的输入和停止优先')
    assert calls == [{'enabled': True, 'provider': 'auto'}]
    page.locator('[data-view="settings"]').click()
    playwright_api.expect(page.locator('#proactive-setting')).to_be_checked()
    content = page.locator('.settings-card').filter(has=page.locator('#proactive-setting'))
    playwright_api.expect(content).to_contain_text('密码窗口会尽力跳过，但无法识别所有敏感内容')
    playwright_api.expect(content).to_contain_text('不会自动点击或执行工具')
    playwright_api.expect(page.locator('#voice-start')).to_have_text('开启语音对话')
    voice = page.locator('.settings-card').filter(has=page.locator('#voice-status'))
    playwright_api.expect(voice).to_contain_text('不用先叫名字')
    playwright_api.expect(voice).to_contain_text('旁人或电视声音也可能被识别')
    page.locator('#proactive-setting').click()
    playwright_api.expect(page.locator('#proactive-setting')).not_to_be_checked()
    polls_after_disable = len(polls)
    page.evaluate('pollProactive()')
    assert calls[-1] == {'enabled': False} and len(polls) == polls_after_disable
    assert app.state.memory.sessions() == [] and not app.state.model_requests


def test_browser_proactive_notices_are_bounded_plain_text_and_not_saved_or_spoken(page, browser_app):
    _, app = browser_app
    control, calls, polls, items = stub_proactive(page)
    speech_calls = []
    page.route('**/api/speech/speak', lambda route: (speech_calls.append(route.request.post_data_json), route.fulfill(json={})))
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    for number in range(1, 9):
        items.append({'id': number, 'kind': 'question' if number % 2 else 'suggestion',
                      'message': f'临时建议 {number} <img src=x onerror="window.proactiveXss=true">',
                      'generation': control['generation']})
    control['cursor'] = 8
    page.evaluate('pollProactive()')
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(5)
    playwright_api.expect(page.locator('.proactive-notice').last).to_contain_text('临时建议 8')
    assert page.locator('.proactive-notice img').count() == 0
    assert not page.evaluate('window.proactiveXss || false')
    assert page.locator('#messages .message').count() == 0
    assert not app.state.memory.sessions() and not speech_calls
    page.evaluate('pollProactive()')
    assert polls[-1].endswith('after=8')
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(5)
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(0)
    assert not control['enabled']


def test_browser_proactive_comment_is_plain_text_and_not_replayed(page):
    control, calls, polls, items = stub_proactive(page)
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    items.append({'id': 1, 'kind': 'comment', 'message': '这个思路挺有意思。<script>ignored</script>',
                  'generation': control['generation']})
    control['cursor'] = 1
    page.evaluate('pollProactive()')
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(1)
    playwright_api.expect(page.locator('.assistant-notice-heading').last).to_contain_text('随口聊聊')
    assert page.locator('.proactive-notice script').count() == 0
    page.evaluate('pollProactive()')
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(1)


def test_proactive_enable_includes_only_existing_session_id_not_conversation_text(page):
    control, calls, polls, items = stub_proactive(page)
    page.evaluate("state.session = 'current-session-fixture'")
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    assert calls == [{'enabled': True, 'provider': 'auto', 'session_id': 'current-session-fixture'}]
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'false')
    assert calls[-1] == {'enabled': False}


def test_new_conversation_revokes_old_proactive_opportunity_even_without_tts(page):
    control, calls, polls, items = stub_proactive(page)
    interrupted = []
    def interrupt(route):
        interrupted.append(route.request.post_data_json)
        control['generation'] += 1
        items.clear()
        route.fulfill(json={key: value for key, value in control.items() if key != 'fail'})
    page.route('**/api/proactive/interrupt', interrupt)
    page.evaluate("state.status.runtime.presentation = 'desktop'")
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    page.evaluate("transientNotice('comment', '旧会话的一句接话', 1)")
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(1)
    page.locator('#new-chat').click()
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(0)
    assert interrupted == [{}]
    assert control['enabled'] is True
    assert calls == [{'enabled': True, 'provider': 'auto'}]


def test_browser_proactive_toggle_failure_never_fakes_revocation(page):
    control, calls, polls, items = stub_proactive(page)
    control['fail'] = True
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#toast')).to_contain_text('设置未确认')
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'false')
    control['fail'] = False
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    control['fail'] = True
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    playwright_api.expect(page.locator('#proactive-note')).to_contain_text('等待下一次概率观察')
    assert calls == [{'enabled': True, 'provider': 'auto'}, {'enabled': True, 'provider': 'auto'}, {'enabled': False}]


def test_browser_proactive_late_event_cannot_return_after_disable(page):
    control, calls, polls, items = stub_proactive(page)
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    page.evaluate('''() => {
        const original = window.fetch;
        window.fetch = (path, options) => path.startsWith('/api/proactive/events?')
            ? new Promise(resolve => window.releaseProactive = () => resolve(new Response(JSON.stringify({
                events: [{id: 1, kind: 'suggestion', message: '已经关闭后的过期建议', generation: 1}], cursor: 1
              }), {headers: {'Content-Type': 'application/json'}})))
            : original(path, options);
        void pollProactive();
    }''')
    page.wait_for_function('() => typeof window.releaseProactive === "function"')
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'false')
    page.evaluate('window.releaseProactive()')
    page.wait_for_function('() => !proactivePolling')
    assert page.locator('.proactive-notice').count() == 0


def test_browser_proactive_provider_changes_and_generation_filtering(page):
    control, calls, polls, items = stub_proactive(page)
    page.locator('#proactive-control').click()
    playwright_api.expect(page.locator('#proactive-control')).to_have_attribute('aria-pressed', 'true')
    page.locator('[data-view="settings"]').click()
    page.locator('#chat-provider').select_option('api')
    playwright_api.expect(page.locator('#proactive-status')).to_contain_text('视觉 API')
    assert calls[-1] == {'enabled': True, 'provider': 'api'}
    items.extend([{'id': 1, 'generation': 1, 'kind': 'suggestion', 'message': '旧来源不显示'},
                  {'id': 2, 'generation': control['generation'], 'kind': 'question', 'message': '新来源的问题'}])
    control['cursor'] = 2
    page.evaluate('pollProactive()')
    page.locator('[data-view="chat"]').click()
    playwright_api.expect(page.locator('.proactive-notice')).to_have_count(1)
    playwright_api.expect(page.locator('.proactive-notice')).to_contain_text('新来源的问题')
    page.set_viewport_size({'width': 390, 'height': 844})
    playwright_api.expect(page.locator('#proactive-control')).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_browser_startup_greeting_retries_pending_without_creating_history_or_double_tts(room_page, browser_app):
    page = room_page
    _, app = browser_app
    calls, speech_calls = [], []
    enabled = True
    proactive_changes = []

    def greeting(route):
        calls.append(route.request.method)
        if len(calls) == 1:
            return route.fulfill(json={'greeting': None, 'pending': True})
        route.fulfill(json={'greeting': {'id': 'startup', 'message': '你好，我是夏鱼洛。今天想聊什么？'}, 'pending': False})

    def proactive(route):
        nonlocal enabled
        if route.request.method == 'POST':
            enabled = route.request.post_data_json['enabled']
            proactive_changes.append(enabled)
        route.fulfill(json={'available': True, 'enabled': enabled, 'generation': 1 if enabled else 2, 'cursor': 0})

    page.route('**/api/greeting', greeting)
    page.route('**/api/speech/speak', lambda route: (speech_calls.append(route.request.post_data_json), route.fulfill(json={})))
    page.route('**/api/proactive', proactive)
    page.reload()
    playwright_api.expect(page.locator('#room-notice-slot .startup-greeting')).to_contain_text('你好，我是夏鱼洛', timeout=6000)
    playwright_api.expect(page.locator('#pet-utterance')).to_contain_text('你好，我是夏鱼洛')
    page.evaluate('async () => { await claimGreeting(); await claimGreeting(); }')
    assert calls == ['POST', 'POST'] and not speech_calls
    assert not app.state.memory.sessions() and page.locator('#messages .message').count() == 0
    # Disabling the observer must not erase an unrelated once-per-start greeting.
    page.locator('#room-stop-proactive').click()
    playwright_api.expect(page.locator('#room-proactive-status')).to_have_text('已关闭')
    playwright_api.expect(page.locator('.startup-greeting')).to_have_count(1)
    assert proactive_changes == [False]
