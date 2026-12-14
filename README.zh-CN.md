# Local Subtitle Studio · 本地字幕工作台

面向 Apple Silicon Mac 的本地批量字幕工具。使用 MLX Whisper 识别音视频，可通过 Ollama 的 TranslateGemma 4B 将已有日语字幕翻译为简体中文。

**V2.4.1 · 预览版** | [English](README.md)

![工作台示意（模拟任务数据）](docs/preview.png)

## 功能

- 普通话、日语、粤语、英语及自动语言检测，批量输出 SRT。
- 日语识别和中文翻译分离，支持断点续跑。
- SHA-256 文件指纹、字幕备份、历史去重与统计。
- 整队列 ETA、磁盘保护、有限重试及损坏音频尽力抢救。
- F5 高级参数面板、独立性能实验室及配置保存。
- 极简蓝色工作台，历史及高级功能按需展开。

## 安装和使用

目标平台为 Apple Silicon Mac、macOS 12+，实际系统要求受 MLX 等依赖限制。先安装 Homebrew 和兼容所选 MLX 版本的 Python，然后运行：

```sh
brew install ffmpeg
python3 -m venv ~/subtitle-env
source ~/subtitle-env/bin/activate
python -m pip install --upgrade pip
python -m pip install mlx-whisper
```

需要日语转中文时，再安装并启动 [Ollama](https://ollama.com/)，执行 `ollama pull translategemma:4b`。首次缺少 Whisper 模型权重时会下载，之后在本机推理。本项目不附带模型权重或第三方运行时。

打开 `Local Subtitle Studio.app`，或在项目目录运行 `bash Start.command` 诊断启动。App 尚未签名和公证；确认源码可信后使用系统隐私与安全性设置单独允许，不要关闭全局安全机制。

详细说明：[使用指南](docs/使用指南.txt) · [参数实验指南](docs/参数实验指南.txt) · [测试记录](docs/测试记录.txt)。

## 验证与局限

本次重新执行 144 项回归测试，143 项通过，1 项跳过（Linux 环境）；不是 Apple Silicon GPU、macOS 原生窗口或整夜运行的实机认证。依赖版本尚未锁定。识别、翻译、音频抢救和 ETA 均存在误差。

历史、字幕备份和配置保存在 `~/Library/Application Support/Local Subtitle Studio Mac/`，不应上传至 GitHub 或随问题报告分享。仅本地使用，不建议将 HTTP 服务暴露至外部网络。

## 许可

项目许可证尚待作者决定。第三方依赖及模型遵循各自许可证；公开源码不等于自动授权再分发。
