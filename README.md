# Not So Minimal Whisper

<p align="center">
  <img src="icons/minimal-whisper.svg" alt="Not So Minimal Whisper logo" width="112" height="112">
</p>

Voice typing and writing for Linux. **Transcribe** turns speech into text. **Write** takes a spoken instruction such as “Write a polite email asking for an extension until Friday” and returns a draft.

## Install

Use Python 3.11+, PySide6, python-xlib and either PipeWire (`pw-record`) or PulseAudio (`parecord`). Install PyGObject and the AT-SPI 2 introspection bindings from your distribution for direct insertion. For example, on Arch with PipeWire:

```bash
sudo pacman -S python pyside6 python-xlib python-gobject at-spi2-core pipewire-audio xdotool
git clone https://github.com/DanielBondi67/Minimal-Whisper.git
cd Minimal-Whisper
./install.sh
```

If your distribution lacks the Python packages, install them before running the installer:

```bash
env_dir="${XDG_DATA_HOME:-$HOME/.local/share}/minimal-whisper/venv"
python3 -m venv --system-site-packages "$env_dir"
"$env_dir/bin/python" -m pip install -r requirements.txt
```

Open **Not So Minimal Whisper** from the application menu or run `~/.local/bin/minimal-whisper-control --settings`. Keep the checkout in place. The installer links to it and sets up desktop autostart with systemd user services where available. Run `./uninstall.sh` to remove those links and services. Settings and credentials are preserved.

## Providers

Run an OpenAI-compatible server such as [LocalAI](https://localai.io/) with a speech model such as [Whisper](https://github.com/openai/whisper), or use a hosted provider. **Providers** lets you set the base URL, key and exact server model ID for each service. Keep the API prefix (usually `/v1`) and omit the operation path.

| Service | Variables | Request |
| --- | --- | --- |
| Transcription | `STT_URL`, `STT_KEY`, `STT_MODEL` | WAV to `/audio/transcriptions` |
| Writing only | `LLM_URL`, `LLM_KEY`, `LLM_MODEL` | Transcript to `/chat/completions` |

There are no built-in provider URLs or model IDs. The LocalAI values in [.env.example](.env.example) illustrate the format. Enter the identifiers your server exposes. Leave keys blank for servers without authentication. Transcription works independently of the writing server. For offline use, run all needed models locally. Hosted endpoints receive the corresponding audio or text.

You can also copy [.env.example](.env.example) to `.env` in the checkout. The **Providers** dialog saves to `$XDG_CONFIG_HOME/minimal-whisper/.env` (normally `~/.config/minimal-whisper/.env`, mode 0600). That file overrides the checkout. Environment variables in the running process take highest priority. Keys are stored as plain text in the private file.

Upgrading from local inference? Existing checkpoints are left on disk. Manage models on the server. Not So Minimal Whisper no longer loads checkpoints or downloads models.

## Use

1. Select the input and language, choose **Transcribe** or **Write**, and start Whisper.
2. Focus an editor. Use **Super+Ctrl+Y** to transcribe or **Super+Ctrl+U** to write. Hold for at least one second and release to finish. A shorter tap keeps recording hands-free. When the indicator says **LOCKED**, press the same shortcut again to finish. Both shortcuts are editable and override the selected mode for that recording. Alternatively click **Record**, then **Finish**. The overlay × cancels the current operation.
3. The app inserts at the caret in the editable field focused when processing finishes. **Always copy** also puts successful results on the clipboard. With it off, insertion leaves the clipboard intact. On X11, install `xdotool` for paste support in common browsers, editors and terminals that do not expose an editable field. This temporarily uses the clipboard and restores its previous contents after a successful paste when **Always copy** is off. If insertion is unavailable, the text stays on the clipboard. The recording indicator briefly shows the destination or an error. If writing fails, the original instruction is copied.

X11 uses Xlib shortcuts and a draggable overlay. Wayland requires a desktop with the Global Shortcuts portal, PySide6.QtDBus and libdbus-1. The compositor controls placement. Both sessions use AT-SPI for editable fields. Tray support is optional. For microphone names use `pactl` or `wpctl`. To customize languages, copy [languages.json](config/languages.json) into the settings directory and keep the `auto` entry.

## Development

Run `python3 -m unittest discover -s tests -q` with loopback sockets available. Run `python3 tools/preview.py` for offscreen Qt screenshots under `/tmp/minimal-whisper-preview`.
