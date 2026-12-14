# Local Subtitle Studio

I built Local Subtitle Studio because I wanted Chinese subtitles for a batch of Japanese videos. Importing each video, waiting for transcription, and then translating the subtitles took too much hands-on work. Now I can pick a whole folder and let my Mac work through the queue. The app generates Japanese `.srt` files first and can optionally translate them into Chinese using Ollama. For transcription only, it also supports Mandarin, Cantonese, and English.

The two features I use most are **batch processing and task history**. I can drop in several videos and see roughly how long the queue will take. If I import the same file again, the app can reuse work it has already done. Transcription and translation run on the Mac, so there’s no need to upload your videos. You’ll need an internet connection for initial setup and model downloads.

**Current status:** I’ve used v2.4.1 myself multiple times. This preview includes the source code, English and Chinese documentation, an interface screenshot, and tests. It’s built for Apple Silicon Macs. There’s no standalone installer yet; follow the setup instructions below.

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
