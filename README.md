# Local Subtitle Studio

A local-first batch subtitle workstation for Apple Silicon Macs. Generate subtitles with MLX Whisper, optionally translate Japanese SRT files to Chinese through a local Ollama instance, and resume long-running jobs without repeating completed work.

**Version 2.4.1 · Preview** | [中文说明](README.zh-CN.md)

![Workbench preview with simulated job data](docs/preview.png)

## Features

- Batch audio/video transcription in Japanese, Mandarin, Cantonese, English, or automatic language detection.
- Japanese-to-Chinese subtitle translation using TranslateGemma 4B via Ollama; separate transcription and translation stages.
- SRT outputs, checkpoints, file-content deduplication and a local SQLite task history.
- Queue ETA, disk space checks, bounded retries and best-effort damaged audio recovery.
- Persistent advanced parameters (F5 / Fn+F5) and isolated benchmark experiments.
- Minimal blue interface with history and advanced controls available on demand.

## Requirements and setup

Target: Apple Silicon Mac, macOS 12 or newer (subject to the installed dependencies' own requirements). The launcher checks for Python 3.9+, but use a Python version supported by your chosen MLX release. Install Homebrew and Python first if needed. For transcription:

```sh
brew install ffmpeg
python3 -m venv ~/subtitle-env
source ~/subtitle-env/bin/activate
python -m pip install --upgrade pip
python -m pip install mlx-whisper
```

For optional Japanese-to-Chinese translation, install and start [Ollama](https://ollama.com/), then run:

```sh
ollama pull translategemma:4b
```

Whisper weights (`mlx-community/whisper-large-v3-turbo`) are fetched on first use if missing. Model downloads need an internet connection; media inference runs locally. Model weights, Python dependencies and FFmpeg are not distributed here.

Open `Local Subtitle Studio.app` on the Mac, or run `bash Start.command` from the project directory for diagnosis. This app is unsigned and not notarized. Review the source before allowing it in macOS Privacy & Security. Do not disable Gatekeeper globally.

## Usage

Select files or a folder, choose a language/task and start. Transcription writes sidecar SRT files; translation takes existing Japanese subtitles. Use History for previous tasks, Settings for tuning and Benchmark Lab to compare parameter sets. See [the detailed Chinese guide](docs/使用指南.txt) and [benchmark guide](docs/参数实验指南.txt).

## Tests

From the repository root:

```sh
cd 'Local Subtitle Studio.app/Contents/Resources'
python3 -m unittest discover
```

Latest local regression check: 144 tests, 143 passed, one skipped in the Linux test environment. Mock browser testing and real FFmpeg tests are documented in [test notes](docs/测试记录.txt). Apple Silicon GPU performance, native WebKit behavior, and overnight operation are not certified by these results. Dependency versions are not yet locked.

## Privacy and limitations

Media processing is local; initial model installation may require network access. Task records and subtitle backups are kept under `~/Library/Application Support/Local Subtitle Studio Mac/`. Do not commit that directory or share it with bug reports. The local HTTP server binds to loopback and is not intended for network exposure. Transcription/translation may be wrong; damaged audio cannot always be recovered. ETA is an estimate. The app is a personal project preview, not a production security-audited service.

## License status

A project license has not yet been selected. Third-party tools and models are subject to their respective licenses. Publicly visible source does not automatically grant redistribution rights.
