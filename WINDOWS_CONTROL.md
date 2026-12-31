# Windows 电脑任务 · 0.1.46 测试版

## 公开能力核查

- 在本机 Codex CLI 0.172.0-alpha.2 的 `codex app-server generate-json-schema` 结果中核对了请求方法和配置结构。公开的 [Windows computer_use 配置](https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/config/src/computer_use.rs) 能描述程序访问规则。[Codex SDK](https://github.com/openai/codex/tree/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/sdk/typescript) 有本地图片输入和自定义工具。没有在检查的协议中找到公开可直接驱动第三方 Windows 桌面的 Skydive 点击或拖放方法。
- [OpenAI Computer Use 示例](https://github.com/openai/openai-cua-sample-app/tree/6dd34b40acc1d002696ccd41aaf0a1f2f2be290c) 展示了观察、执行和复核流程。示例里的 Responses 和 ComputerToolset 需要单独的模型访问与用量。日常 Codex ChatGPT 登录继续用原有 CLI。视觉规划使用原有只读禁工具的图片与结构化输出通道，保留用户主动选择的 API，不自动切换。
- 本机执行使用随包已有的 pywin32、PyAutoGUI、pythonnet 和 Windows 自带的 UI Automation、Shell、SendInput。图像只提供给所选规划器，执行权由本机代码检查。未导入示例的代码执行环境、屏幕回放或训练权重。相关许可沿用 THIRD_PARTY_NOTICES 和包内 notices。

## 执行边界

Windows App 中的开关、消息授权、授权代次、审批、启动健康检查都要满足。本机命令逐段整句匹配，组合不超过 8 步。可打开资源管理器、可用本地盘、记事本、系统设置。设置支持显示、声音、蓝牙、关于和应用和功能。按名称可切换上述应用。快捷键仅 Win+E、Win+I 和 Alt+Tab。记事本输入限 256 个可打印字符，不使用剪贴板。发送的指令属于普通聊天历史，请勿在指令中填写秘密。

视觉任务要显式写「视觉任务：目标」。每次只请求下一步，模型不能写脚本或控制键盘。仅允许移动、滚动、经 UIA 复核的有限导航点击。上一步的动作和画面变化用于重新规划，拒绝重复位置，最多六轮。指令中的操作确认不等于对屏幕上其他指令的授权。单次截图定位仍要求坐标与截图一致。截图可能包含其他应用，敏感信息过滤不能覆盖全部自绘控件。仅在可信、无隐私信息的桌面使用。

真实数据以工具的 task_result 为准。verified 表示已核实指定条件，partial 表示先前部分步骤已核实，failed 表示未达成或无法完成首步，paused 为接管或停止，unverified 表示需要核对实际效果。耗时按单调时钟计算。步数指记录到结果的逻辑操作，不等于系统输入事件数。已中断的步骤可能有局部效果，程序不会自动回滚、重新提交或自称成功。

## 本机示范

学习与执行分别授权。物理左键观察仅处理当前前台窗口的普通 Win32 Button，跳过已知敏感窗口、密码样式输入框、敏感按钮和程序注入的动作。模型目录中 mouse-buttons.json 延续旧版最多 256 个指纹，每项计数封顶 10。mouse-routes.json 保存程序指纹、九宫格区域和 15 秒内的相邻前序，每项最多四个前序。应用和按钮标识经散列，仍应视为私人数据。暂停时不使用推荐，清除仅删除这两个当前文件。加密备份或历史快照需要分开管理。

匹配必须仍然可见。重复标签需要在本轮显式连续点击中已选择前一个按钮，并且只有一个候选符合至少两次相邻示范、程序与区域条件。点击前再次解析，不依赖旧的屏幕坐标。移动窗口、重命名、完全自绘按钮和网页可能无法匹配。这是局部顺序学习，不会从演示推断任意任务意图。

## 验证

云端运行 `.venv/bin/python -m pytest -q`，包含浏览器真实请求、本机平台替身、示范前后对照与中断测试。Windows Actions 先走原生回桌面和重复指令，再运行受控截图定位和真实窗口任务。Windows 命令报告区分受控规划、真实系统响应与跳过的盘符。安装包验收和隔离目录旧版覆盖另有独立报告。真人接管、私人工作区、不同 Windows 版本、DPI 和真实模型仍需另测。
