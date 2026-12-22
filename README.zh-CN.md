# Nyx — Windows AI 助手

[English](README.md) · [Русский](README.ru.md) · **简体中文**

Nyx 是一款面向 Windows 10/11 的开源 AI 桌面代理。它可以观察屏幕、接收语音或文字指令、操作窗口和界面控件，并在结束任务前检查实际结果。

本项目是 [Kryzern/Nyx](https://github.com/Kryzern/Nyx) 的扩展分支，由 [@zmlsaggg](https://github.com/zmlsaggg) 维护；保留上游项目的原始作者信息、署名和许可证。

## 功能

- 通过 Gemini Live、OpenAI Realtime 或 Grok Voice 同时处理屏幕与语音。
- 使用 Windows UI Automation 操作按钮、文本框、菜单和标签页；对不提供辅助功能接口的应用，则根据屏幕图像操作。
- 使用 Nyx 自己的虚拟光标，不必占用用户的物理鼠标。
- 每一步之后重新观察屏幕，并在报告完成前验证结果。
- 支持 Nyx、Alice、Cortana、Siri、Alexa、Google Assistant 和 Bixby 球形助手皮肤。
- 提供原生 Windows 应用和实验性的 Android 悬浮助手。

## 安装

1. 打开 [Releases](https://github.com/zmlsaggg/NyxExtended/releases/latest)，下载 Nyx-<version>-x64-setup.exe。
2. 运行安装程序；无需单独安装 Python。
3. 按 Ctrl+Space 打开 Nyx 并输入任务。
4. 按 Ctrl+Shift+Space 开始语音模式。API 密钥可以稍后在 /settings 中添加。

语音提供商与 Android 的详细说明分别见 [VOICE_PROVIDERS.md](docs/VOICE_PROVIDERS.md) 和 [ANDROID.md](ANDROID.md)。

## HUD 设置

点击麦克风和音量按钮旁边的齿轮图标：

| 设置 | 说明 |
|---|---|
| 面板背景 | Matte：原始磨砂样式；Glass：透明玻璃；Crystal：更清透的材质 |
| 成功后重复 | 默认关闭。只有上一轮完整结束并返回 done 后，才会启动下一轮 |
| 多窗口任务 | 在主窗口下方再打开两个 Nyx 窗口；每个窗口可以执行独立任务 |
| 允许手动鼠标 | Nyx 工作时仍可移动物理鼠标和点击。键盘接管和紧急停止仍然有效 |
| 唤醒名称模式 | 只有说出 “Nyx”、“Cortana” 或 “Alice” 后，语音指令才会被接受 |

输入提示会随皮肤变化，例如 Ask Cortana。点击助手球会播放向外扩散的动画波纹；皮肤切换箭头也缩小了。

**唤醒模式的隐私说明：** 当前实现是在已连接的 Live 语音会话中筛选识别出的文本，并不是完全离线的本地唤醒词识别器。只要 Live 会话处于开启状态，音频就仍会发送给所选语音服务商，即使尚未说出唤醒名称。若要实现完全本地的唤醒，需要单独集成本地关键字识别引擎。

## 任务重复与防止循环

重复模式默认关闭。开启后，Nyx 会在前一个独立进程成功完成后才启动下一轮，不会让两个任务同时运行。

每次成功点击后，代理必须检查更新后的屏幕并重新规划。完全相同的已成功点击操作会被拦截；若确实需要连续点击多个位置，应将这些点击作为一个动作批次发送。

## 安全

Nyx 会操作真实的 Windows 应用，在陌生界面中仍可能犯错。请检查自动化操作，不要给予无人监管的访问权限。必要时可按 F12 紧急停止；关闭手动鼠标模式时，移动鼠标也可中断任务。

## 从源码构建

需要 Python 3.12 和 Rust：

~~~powershell
git clone https://github.com/zmlsaggg/NyxExtended.git
cd NyxExtended
py -3.12 -m venv .venv
.\\.venv\\Scripts\\pip install -r requirements.txt
cargo build --release --manifest-path bar\\Cargo.toml
scripts\\Nyx.cmd
~~~

[发布版本](https://github.com/zmlsaggg/NyxExtended/releases) · [Android](ANDROID.md) · [语音服务商](docs/VOICE_PROVIDERS.md) · [Forge 移植范围](docs/FORGE_SCOPE.md)
