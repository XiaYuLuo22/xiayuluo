"""Local, bounded Windows tasks. Only the current authenticated text can grant steps."""
import asyncio
from dataclasses import dataclass
import re
from threading import Event
from time import monotonic

from pydantic import Field

from .tools import Arguments


PRIVATE = re.compile(r'密码|口令|验证码|密钥|支付|付款|转账|银行卡|银行|信用卡|登录|登陆|结算|钱包|'
                     r'passw(or)?d|passcode|secret|token|checkout|payment|banking|sign.?in|log.?in|'
                     r'1password|bitwarden|keepass|lastpass|credential|incognito|inprivate|无痕|隐私浏览', re.I)
CONFIRM = re.compile(r'删除|永久|卸载|格式化|购买|下单|提交|发送|发布|授权|允许|确定|确认|同意|安装|'
                     r'关闭|重启|关机|保存|下载|上传|执行|运行|清空|移除|退出|'
                     r'\b(delete|remove|buy|install|send|submit|allow|confirm|ok|save|run|yes)\b', re.I)
DISCUSSION = re.compile(r'不要|不能|别|禁止|停止|取消|如何|怎么|为什么|解释|示例|代码|假如|如果|[?？\x60]')
PREFIX = re.compile(r'^(?:(?:请|帮我|麻烦|替我|现在|立即|用鼠标|先)[，,\s]*)*')
APPS = {'文件资源管理器': 'explorer', '资源管理器': 'explorer', '此电脑': 'explorer',
        '记事本': 'notepad', '设置': 'settings', '系统设置': 'settings'}
PAGES = {'显示': 'display', '显示器': 'display', '显示设置': 'display', '声音': 'sound',
         '声音设置': 'sound', '蓝牙': 'bluetooth', '关于': 'about', '应用和功能': 'appsfeatures'}
SHORTCUTS = {'win+e': 'explorer', 'win+i': 'settings', 'alt+tab': 'switch'}


@dataclass(frozen=True)
class Step:
    kind: str
    value: str = ''


def parse_goal(text):
    """Compile a complete imperative. Unknown suffixes never run a valid prefix."""
    text = PREFIX.sub('', text.strip()).rstrip('。！! ')
    if not text or len(text) > 600 or DISCUSSION.search(text):
        return ()
    if text.startswith(('视觉任务：', '视觉任务:')) and text[5:].strip():
        return (Step('vision', text[5:].strip()),)
    # Single-line literal at the end. Never reinterpret punctuation inside it as commands.
    literal = re.fullmatch(r'(.+?)(?:，|,)?(?:然后|接着|再|并且|并)?(?:输入|键入|写入)(?:文字)?[：: ]*(.+)', text)
    if literal:
        text, value = literal.groups()
        value = value.strip()
        if (value[0:1], value[-1:]) in {('“', '”'), ('「', '」'), ('"', '"')}:
            value = value[1:-1]
        if not value or len(value) > 256 or not value.isprintable():
            return ()
    parts = re.split(r'\s*(?:[，,、；;]\s*(?:然后|接着|再|并且|并)?|然后|接着|再|并且|并)\s*', text)
    steps = []
    for part in parts:
        part = part.strip()
        if part in ('切换窗口', '切换到上一个窗口', '切换到下一个窗口'):
            steps.append(Step('switch'))
        elif match := re.fullmatch(r'(打开|启动|进入|切换到|切回|切到)(.+)', part):
            verb, target = match.groups()
            target = target.strip()
            if verb in ('切换到', '切回', '切到'):
                if target not in APPS:
                    return ()
                steps.append(Step('focus', APPS[target]))
            elif target in APPS:
                steps.append(Step(APPS[target]))
            elif re.fullmatch('[a-zA-Z] *盘', target):
                steps.append(Step('drive', target[0].upper()))
            elif target in PAGES:
                steps.append(Step('page', PAGES[target]))
            else:
                return ()
        elif part in ('回到桌面', '显示桌面', '返回桌面'):
            steps.append(Step('desktop'))
        elif match := re.fullmatch(r'(?:按下|按|快捷键)\s*(win\+[ei]|alt\+tab)', part, re.I):
            steps.append(Step('shortcut', match[1].lower()))
        elif match := re.fullmatch(r'(?:找到|查找|定位到|进入)\s*(.+?)(?:选项)?', part):
            if not steps or steps[-1].kind != 'settings' or match[1] not in PAGES:
                return ()
            steps.append(Step('page', PAGES[match[1]]))
        elif match := re.fullmatch(r'(?:将|把|拖动|拖拽)(.{1,50}?)(?:拖动到|拖放到|拖到|到)(.{1,50})', part):
            if '拖' not in part:
                return ()
            steps.append(Step('drag', '\n'.join(match.groups())))
        elif match := re.fullmatch(r'(?:点击|单击|点一下)\s*(.{1,64})', part):
            steps.append(Step('button', match[1].strip('「」“”" ').removesuffix('按钮')))
        else:
            return ()
    if literal:
        if not steps or steps[-1].kind != 'notepad':
            return ()
        steps.append(Step('type', value))
    if len(steps) == 1 and steps[0].kind in {'button', 'desktop'}:
        return ()  # Preserve the dedicated single-action routes.
    return tuple(steps) if 0 < len(steps) <= 8 and all(a != b for a, b in zip(steps, steps[1:])) else ()


def needs_confirmation(goal):
    return bool(CONFIRM.search(goal) or any(step.kind in {'type', 'shortcut', 'drag', 'button', 'vision'}
                                          for step in parse_goal(goal)))


class TaskArguments(Arguments):
    goal: str = Field(min_length=1, max_length=600)
    generation: int = Field(strict=True, ge=0)
    provider: str = Field(pattern='^(codex|api)$')


class Paused(ValueError):
    pass


class ComputerTask:
    name = 'desktop_task'
    title = 'Windows 电脑任务'
    description = '仅本机明确文字指令，可随时移动鼠标或按 Esc 中止。'
    arguments = TaskArguments

    def __init__(self, mouse, native_ready, planner, transport):
        from .windows_control import WindowsSession
        self.mouse, self.native_ready = mouse, native_ready
        self.planner, self.transport = planner, transport
        self.session_factory = WindowsSession

    def available(self):
        status = self.mouse.status()
        ok = status['enabled'] and status['available'] and self.native_ready()
        return ok, '' if ok else '请在 Windows App 开启鼠标控制后重新发送。'

    async def execute(self, arguments):
        steps = parse_goal(arguments.goal)
        if not steps or PRIVATE.search(arguments.goal):
            raise ValueError('任务超出本机允许范围，未执行。')
        cancelled = Event()
        loop = asyncio.get_running_loop()

        def check():
            if cancelled.is_set() or not self.native_ready():
                raise Paused('任务已取消或本机窗口不可用。')
            self.mouse.check(arguments.generation)

        def locate(session, message, snapshot):
            pending = asyncio.run_coroutine_threadsafe(self.mouse.run_plan(
                self.planner.plan(message, snapshot, arguments.provider, self.transport),
                arguments.generation), loop)
            try:
                while not pending.done():
                    session.check()
                    cancelled.wait(.03)
                return pending.result()
            finally:
                pending.cancel()

        def work():
            with self.mouse.exclusive():
                check()
                with self.session_factory(self.mouse, check) as session:
                    return run_steps(steps, session, lambda msg, snap: locate(session, msg, snap))

        try:
            result = await asyncio.to_thread(work)
            return {'message': result['message'], 'task_result': result}
        finally:
            cancelled.set()


def run_steps(steps, session, locate):
    started = monotonic()
    trace = []
    state, message = 'verified', '所有步骤均已核实。'
    for step in steps:
        before = monotonic()
        try:
            session.check()
            if step.kind == 'vision':
                detail = session.visual_loop(step.value, locate, trace)
            else:
                detail = session.perform(step)
            session.check()
        except Paused as error:
            state, message = 'paused', str(error)
            break
        except Exception as error:
            state = 'partial' if trace else 'failed'
            message = str(error) if type(error) is ValueError else f'Windows 无法完成或核实该步骤（{type(error).__name__}）。'
            break
        if step.kind != 'vision':
            trace.append({'action': step.kind, 'elapsed_ms': round((monotonic() - before) * 1000),
                          'verified': detail is None})
        if detail:
            state, message = 'unverified', detail
            break
    labels = {'verified': '已完成', 'partial': '部分完成', 'failed': '未完成',
              'paused': '已暂停，请重新发出指令', 'unverified': '结果待核实'}
    verified = sum(row['verified'] for row in trace)
    elapsed = round((monotonic() - started) * 1000)
    return {'state': state, 'message': f'{labels[state]}，核实 {verified} 步，用时 {elapsed} 毫秒。{message}',
            'steps': len(trace), 'elapsed_ms': elapsed, 'trace': trace}
