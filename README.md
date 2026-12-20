# rinzler-voice

A push-to-talk voice pill for Wayland desktops. Press a hotkey, speak, and your words are typed into whatever window has focus. Start a sentence with "Rinzler" and the request goes to a local coding agent instead, with the reply spoken back through neural TTS.

![Dictation mode](docs/pill-listening.png)

![Agent mode after the wake word](docs/pill-agent.png)

## How it works

The project is split into two processes so the UI never blocks on audio or network I/O.

| Process | File | Responsibility |
| --- | --- | --- |
| Overlay | `rinzler_voice.py` | GTK4 + `gtk4-layer-shell` smoked-glass pill anchored above all windows. Draws a live waveform at 60 fps, shows state (`DICTATE`, `RINZLER`, thinking, reply) and listens on a Unix socket for commands. |
| Worker | `voice_worker.py` | Captures 16 kHz mono PCM from PipeWire (`parec`), runs adaptive-noise VAD, streams audio to Whisper, cleans fillers, types the result with `ydotool`, or routes wake-word requests to the agent and speaks the reply with `edge-tts`. |

The two talk over newline-delimited JSON on stdin/stdout.

### Details worth knowing

- **Adaptive VAD.** The noise floor is tracked continuously, so speech detection holds up in a quiet room and next to a fan. Commit happens after 1.5 s of silence; a 6 s no-speech timeout dismisses the pill.
- **Two STT backends.** With `GROQ_API_KEY` set, audio goes to Groq's hosted `whisper-large-v3-turbo` over a kept-alive TLS connection with delta previews while you speak. Without a key it falls back to local `faster-whisper` (`base.en`, CPU, int8). No key is required to use it.
- **Wake-word routing.** A tolerant regex catches common mis-hearings ("rinsler", "rizzler", "wrestler") and switches the pill into agent mode mid-utterance, so the colour shift happens before you finish talking.
- **Instant filler cleanup.** "um", "uh", "er" are stripped with a regex rather than an LLM round-trip, so dictation output appears with zero added latency.
- **ASCII-safe typing.** Smart quotes and Unicode punctuation are normalized before being handed to `ydotool`, which otherwise drops them.

## Requirements

- A Wayland compositor that supports `wlr-layer-shell` (Hyprland, Sway, KDE Plasma 6, river, ...)
- PipeWire (`parec`, `pw-play`), `ydotool` with `ydotoold` running, `ffmpeg`
- Python 3.11+, PyGObject, `gtk4` and `gtk4-layer-shell`
- Optional: an agent CLI for wake-word mode. Defaults to `agy` on `PATH`; override with `RINZLER_AGENT_BIN`.

Arch / CachyOS:

```bash
sudo pacman -S gtk4 gtk4-layer-shell python-gobject ydotool ffmpeg pipewire-pulse
systemctl --user enable --now ydotool
```

## Install

```bash
git clone https://github.com/imalharr/rinzler-voice
cd rinzler-voice
python -m venv .venv --system-site-packages   # system site-packages exposes PyGObject
.venv/bin/pip install -r requirements.txt
cp .env.example .env                          # optional: add a Groq key
```

Run the overlay (it starts the worker itself):

```bash
.venv/bin/python rinzler_voice.py
```

## Controls

The overlay listens on `/tmp/rinzler_voice.sock`. Bind these to keys in your compositor:

```bash
echo toggle | socat - UNIX-CONNECT:/tmp/rinzler_voice.sock   # start / stop listening
echo hide   | socat - UNIX-CONNECT:/tmp/rinzler_voice.sock   # dismiss
echo "demo hello world" | socat - UNIX-CONNECT:/tmp/rinzler_voice.sock  # preview the UI without a mic
```

Hyprland example:

```ini
bind = SUPER, V, exec, echo toggle | socat - UNIX-CONNECT:/tmp/rinzler_voice.sock
```

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `GROQ_API_KEY` | empty | Enables hosted Whisper. Empty means local `faster-whisper`. |
| `GROQ_STT_MODEL` | `whisper-large-v3-turbo` | Groq model id. |
| `RINZLER_AGENT_BIN` | `agy` on `PATH` | Agent CLI invoked for wake-word requests. |
| `RINZLER_VOICE_PYTHON` | `.venv/bin/python` | Interpreter used to launch the worker. |

## Privacy

Audio is only captured while the pill is open. Nothing is recorded to disk except the temporary TTS reply at `/tmp/rinzler_reply.mp3`. With no Groq key configured, everything runs offline.

## License

MIT
