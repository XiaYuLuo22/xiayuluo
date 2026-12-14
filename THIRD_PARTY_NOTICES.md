# 第三方组件

前端仅保留以下官方发布版的浏览器运行文件和许可证，不需要 npm 安装或在线 CDN。

| 项目 | 锁定版本 | 用途 | 许可证 |
| --- | --- | --- | --- |
| [Marked](https://github.com/markedjs/marked) | 18.1.0 | 对话 Markdown、列表、表格和代码块排版 | MIT；原始 LICENSE 另含上游 Markdown 许可说明 |
| [DOMPurify](https://github.com/cure53/DOMPurify) | 3.4.16 | 过滤 Markdown 解析得到的 HTML | Apache-2.0 或 MPL-2.0，保留两份原始许可 |

文件在 `assistant/static/vendor/`。其中 `marked.js` 是官方 `lib/marked.umd.js`；`dompurify.js` 是官方 `dist/purify.min.js`。仅重命名，内容与许可证均未修改。

下载地址、npm SHA-512 integrity、各文件 SHA-256、官方仓库和版本记录在 `tools/frontend-vendor.lock.json`。更新依赖时，必须先核对官方发布内容及许可证，再更新锁定信息并运行浏览器测试；校验失败时应调查下载来源，不能改掉预期校验值来绕过失败。

Python 依赖通过 `pyproject.toml` 和 `requirements.lock` 管理，包括 FastAPI、Uvicorn、HTTPX、python-dotenv，以及可选 PyAutoGUI、Pillow、pytest、Playwright；这些依赖通过发行包安装，没有复制它们的仓库。测试与运行需要的环境依赖保留在 `.venv` 中。

## 桌宠模型

Windows 房间和置顶桌宠使用 Live2D 官方样例 **Mao Niziiro**。模型、纹理、姿势和动作来自 Cubism Web Samples 5-r.5 的固定提交。官方样例条款、素材协议和 Cubism Core 协议随包提供，安装时可阅读。[模型来源](https://github.com/Live2D/CubismWebSamples/tree/ed1e0b714826d92469b9e51cacc3346f4e393f03/Samples/Resources/Mao) · [素材与运行库许可](assistant/static/pet/LIVE2D-LICENSES.txt)

This content uses sample data owned and copyrighted by Live2D Inc. The sample data are utilized in accordance with terms and conditions set by Live2D Inc. This content itself is created at the author’s sole discretion.

Mao 使用官方 Cubism Core 5.0.0 和 Cubism Web Framework 5-r.1。Core 保留原始发布字节和版权说明，采用 Live2D Proprietary Software License。Framework 采用 Live2D Open Software License，使用 esbuild 0.25.12 打包模型、姿势、动作、矩阵和 WebGL 渲染模块，原始许可随包提供。模型与运行库的来源及散列记录在 `tools/frontend-vendor.lock.json`，在本机离线加载。全身静态图来自官方 SDK 渲染的中性姿态。Mao 的应用和快捷方式图标使用同一姿态的头像裁切。[Core 授权](https://github.com/Live2D/CubismWebSamples/tree/ed1e0b714826d92469b9e51cacc3346f4e393f03/Core) · [Framework 源码](https://github.com/Live2D/CubismWebFramework/tree/2d3596a2b1152b2edb684ded43d38a280ce3f49c) · [SDK 发行条件](https://www.live2d.com/en/download/cubism-sdk/release-license/)

重新打包 Cubism Web Framework 时，将 `tools/pet-runtime/cubism-web-entry.ts` 放在上述固定版本的 Framework 源码根目录，使用 esbuild 0.25.12 生成面向浏览器的 ES2020 模块。另保留生成文件的版权说明。

### 0.1.26 的 Arch-chan

0.1.26 使用作者以 CC0 1.0 发布的 Arch-chan 模型和纹理。源版本为 `ed43dcf7e88d56f79d2e42fecb084bf6923f44e0`，许可原文位于 `assistant/static/pet/ARCH-CHAN-LICENSE.txt`。[作者发布仓库](https://github.com/Speykious/arch-chan/tree/ed43dcf7e88d56f79d2e42fecb084bf6923f44e0)

本地 WebAssembly 运行 Ayagami 的 `.moc3` 模型加载和变形代码。Ayagami 采用 MIT 或 Apache-2.0（本项目使用 MIT），锁定提交为 `b7bcb8cdedc2adc970ae88fdb6ef6bdbe038ca46`。依赖版本锁在 `tools/pet-runtime/Cargo.lock`，许可文本随 Windows 包放在 `assistant/static/pet/RUNTIME-LICENSES.txt`。WebAssembly 许可仅用于桌宠的本地 worker，界面通过 WebGL 绘制模型。运行时从本机静态目录读取所需文件。[Ayagami 源码](https://github.com/AyagamiDev/ayagami/tree/b7bcb8cdedc2adc970ae88fdb6ef6bdbe038ca46)

重新构建变形模块时，使用 Rust 1.97.0 和 `wasm32-unknown-unknown` 目标。随包提供的模块、纹理和静态预览由 `tools/frontend-vendor.lock.json` 记录 SHA-256。静态预览来自中性姿态的本地渲染，WebGL 无法启动时使用该预览。

```bash
cargo +1.97.0 build --manifest-path tools/pet-runtime/Cargo.toml --locked --release --lib --target wasm32-unknown-unknown
cp tools/pet-runtime/target/wasm32-unknown-unknown/release/xiayuluo_pet_pose.wasm assistant/static/pet/pose.wasm
python tools/vendor_frontend.py --check
```

## 本地视觉与主动决策组件

可选 `control` 依赖组由官方 PyPI 发行包安装，Windows 源码启动器、安装包构建包含此组；Linux开发可显式安装 `.[control]`。导入/安装不启动截图或鼠标，功能仍需在原生 App 明确开启。没有下载预训练权重、训练私人数据或新增云服务。

| 上游 | 锁定版本 | 用途与许可证 |
| --- | --- | --- |
| [transitions](https://github.com/pytransitions/transitions) | 0.9.3 | 本地目标/事件状态机，MIT；间接依赖 six 1.17.0（MIT） |
| [MSS](https://github.com/BoboTiG/python-mss) | 10.2.0 | 本人明确开启后的本地屏幕采集，MIT |
| [opencv-python-headless](https://github.com/opencv/opencv-python) | 4.14.0.94 | 无Qt界面的图像处理与复核；打包脚本MIT，OpenCV核心Apache-2.0，wheel自带第三方许可 |
| [NumPy](https://github.com/numpy/numpy) | 2.4.2 | 有界图像数组；BSD-3-Clause及wheel内的第三方许可 |

来源为 `https://pypi.org/project/transitions/0.9.3/`、`https://pypi.org/project/mss/10.2.0/`、`https://pypi.org/project/opencv-python-headless/4.14.0.94/` 与 `https://pypi.org/project/numpy/2.4.2/`。选择OpenCV 4.x而非未经本项目验证的5.x，保留现有NumPy/Pillow和独立训练环境的兼容版本。

OpenCV wheel可包含FFmpeg等额外组件，不能只保留MIT/Apache简称：实际wheel的 `LICENSE.txt`、`LICENSE-3RD-PARTY.txt`（含适用的LGPL文本）必须随发行包保留。构建/源码入口为上游 [opencv-python](https://github.com/opencv/opencv-python) 及其引用的OpenCV/第三方源码；正式分发须结合实际wheel的二进制组成履行适用的源码提供等义务，不能将此简表当作完整许可履行声明。Windows构建从实际安装的distribution收集完整LICENSE/COPYING/NOTICE，按原始相对路径放入 `licenses/<distribution>/`，避免同名许可覆盖；NumPy各子组件的许可亦保留。不需要Qt或其他`cv2`发行变体，不同时安装多个OpenCV wheel。组件本身不表示已达到高频实时控制或真实桌面操作验收。

独立的视觉动作学习实验使用官方 [PyTorch](https://github.com/pytorch/pytorch) 2.14.1+cpu（BSD风格许可及随wheel提供的第三方许可）和 [NumPy](https://github.com/numpy/numpy) 2.4.2（BSD-3-Clause），约束记录在 `requirements-vision.lock`。CPU wheel来自 `https://download.pytorch.org/whl/cpu`，NumPy由PyPI发行包安装；没有复制Neuro/Among Us的GPL代码、模型权重或训练数据，模型结构与合成图像生成器为本项目自行实现。实验代码与权重不加入普通App安装包；若以后分发训练运行环境，仍须保留所安装wheel中的完整许可证和第三方NOTICE，不能只用此说明代替。

桌面 App 使用 [pywebview](https://github.com/r0x0r/pywebview) 6.2.1（BSD-3-Clause）；Windows 使用系统 Microsoft WebView2 和 pythonnet 适配层。构建工具为 [PyInstaller](https://github.com/pyinstaller/pyinstaller) 6.22.3，其 GPL 许可附带允许分发所构建程序的特殊例外。构建脚本会收集已安装依赖的许可证到发行包 `licenses/`，并保留此说明。WebView2 Runtime 通过微软的系统安装方式提供，未随源码包复制或修改。

## 离线语音（源码测试功能）

采用官方 [Vosk API](https://github.com/alphacep/vosk-api)：Android Maven 0.3.75、Windows PyPI 0.3.45，Apache-2.0；Android 使用 [JNA](https://github.com/java-native-access/jna) 5.18.1（Apache-2.0 或 LGPL-2.1-or-later，本分发选择 Apache-2.0）。来源及已获取的 Android AAR 校验值在 `tools/voice-sources.json`。JNA 5.18.1 原始 LICENSE 与 AL2.0 保存在 tools/licenses/，随构建复制。R8 保留 JNA 反射和原生符号所需类，构建继续收集原始许可与 NOTICE。

中文模型采用官方 `vosk-model-small-cn-0.22`，已在官方 `https://alphacephei.com/vosk/models` 目录核对 Apache-2.0 许可，并与官方 model-list.json 发布大小/MD5 比对，固定归档 SHA-256。Vosk 上游原始 Apache 许可保留在 `tools/licenses/vosk-COPYING`，随双端构建复制；模型自带 README 原样保留。构建准备工具保留 HTTPS/哈希验证，不把这些校验冒称上游数字签名。来源与验收见 VOICE.md 和 tools/voice-sources.json。

Windows 最终转写采用 FunAudioLLM 的 [SenseVoiceSmall](https://github.com/FunAudioLLM/SenseVoice) 与 [k2-fsa sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 的 2024-07-17 INT8 转换。模型名称、来源、作者及 FunASR 模型协议随安装包保存。固定归档、权重和词表的 SHA-256 见 `tools/voice-sources.json`。 [模型协议](tools/sensevoice-model-license.txt)

Windows 本地朗读使用 hexgrad 的 Kokoro-82M v1.1-zh 模型及 k2-fsa sherpa-onnx INT8 转换，选用预置音色 `zf_028`。模型及归档应用 Apache-2.0 许可。构建固定归档与实际随包文件的 SHA-256，在 `_internal/assistant/local-voice-model` 保留上游 `LICENSE` 和 `README.md`。 [Kokoro 模型](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh) · [sherpa-onnx 转换](https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models)

Windows 可选 [python-sounddevice](https://github.com/spatialaudio/python-sounddevice) 0.5.6（MIT，调用 PortAudio）用于麦克风输入。打包脚本从已安装依赖中收集许可。独立 JVM 状态机测试使用 Kotlin 2.2.10（Apache-2.0）与 JUnit 4.13.2（EPL-1.0），不把测试依赖打进 APK。

Windows 使用 pywin32 311（PSF）读取标准窗口按钮及调用系统 Shell 显示桌面。 [pywin32](https://github.com/mhammond/pywin32)

Windows 输入转换使用 [Python-SoXR 1.2.0](https://github.com/dofuuz/python-soxr/tree/v1.2.0)（LGPL-2.1-or-later，原始源码和构建说明在该版本中），分句使用 [webrtcvad-wheels 2.0.14.post1](https://pypi.org/project/webrtcvad-wheels/2.0.14.post1/)（MIT 与内含的 WebRTC 许可）。两者通过独立的 Python 原生扩展随 Windows 包提供，保留实际 wheel 的许可证和许可文本。Android 继续使用其原生音频实现。

录音回放实验使用 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 的 SenseVoice INT8 转换。模型遵循 [SenseVoiceSmall 上游说明](https://github.com/FunAudioLLM/SenseVoice#license) 中的模型条款，评测模型和样本不随 App 分发。

## 手机 App 其余开发依赖

更新模块使用 [cryptography](https://github.com/pyca/cryptography) 50.0.2（Apache-2.0 或 BSD-3-Clause）验证 Ed25519，间接依赖 CFFI 2.1.1（MIT）及 pycparser 3.11（BSD-3-Clause），版本锁在 `requirements.lock`，原始许可随 Windows 发行包收集。手机使用 [noble-curves](https://github.com/paulmillr/noble-curves) / [noble-hashes](https://github.com/paulmillr/noble-hashes) 2.4.0（MIT）作相同签名校验，并使用官方 Expo FileSystem 58.0.9、IntentLauncher 58.0.3、Application 58.1.2（MIT）下载/校验 APK、打开系统安装器及获取已安装版本；精确 npm 来源与 integrity 在锁文件中，原始许可随 APK 收集。

手机源码不复制上游仓库或安装包，依赖经官方 npm 发布获取；精确版本、来源和 integrity 保存在 `mobile/package-lock.json`。运行依赖与原生模块版本以 Expo 58.0.14 的官方 `bundledNativeModules.json` 为依据：

| 上游 | 版本 | 用途与许可 |
| --- | --- | --- |
| [Expo](https://github.com/expo/expo) | 58.0.14 | 原生构建框架与 expo/fetch，MIT |
| Expo SecureStore / StatusBar | 58.0.2 / 58.0.3 | 系统安全存储与状态栏，MIT，同上游 |
| [React](https://github.com/facebook/react) / React DOM | 19.3.0 | 界面运行时及仅布局用的 Web 预览，MIT |
| [React Native](https://github.com/facebook/react-native) | 0.88.0 | 原生跨平台控件，MIT |
| [Safe Area Context](https://github.com/AppAndFlow/react-native-safe-area-context) | 5.10.1 | 手机安全区域，MIT |
| [React Native Web](https://github.com/necolas/react-native-web) | 0.21.4 | 仅开发预览，MIT |
| [TypeScript](https://github.com/microsoft/TypeScript) | 7.0.2 | 类型检查，Apache-2.0 |

手机安装包分发时需要随产物保留上述依赖及间接依赖所要求的许可证，不得以此简表替代原始许可。私人 Android 构建脚本收集实际安装的 npm 许可证与 JAR/AAR 中的许可、NOTICE，并保留 Maven POM 的许可来源记录到 APK 的 `assets/licenses/`；工具链本身不打包进 APK。当前 Expo 开发工具链有未解决的 npm audit 告警，验收边界和风险记录在 MOBILE.md；未盲目降级或绕过完整性校验。

## Breeze Blue 桌面朗读

Windows 可选的「大肥鱼·机灵版」使用 Breeze Blue HTTPS 语音合成服务及用户自己的 API Key，用量由该账户承担。固定接口和 PCM 格式参考 TEN Framework 的公开 Breeze TTS 扩展。 [Breeze Blue 音色](https://breezeblue.ai/zh/voice-library/dafeiyu-clever-girl-voice-vu3nxkd5578wc) · [TEN Framework Breeze TTS](https://github.com/TEN-framework/ten-framework/tree/86b161cec662f72c06c8387172899c2dc131b5a7/ai_agents/agents/ten_packages/extension/breeze_tts_python)
