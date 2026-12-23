# musicbot

A small desktop app that plays audio into a Mumble server as its own bot user:

- **PC audio**: any PipeWire/PulseAudio source: a mic or line-in, your whole
  desktop output, or a dedicated **Musicbot** virtual output that you route single
  apps into (button in the app, then move the app's playback to "Musicbot" in
  pavucontrol, qpwgraph or similar).
- **Files & URLs**: a play queue of local files, internet radio / direct stream
  URLs, and page URLs (SoundCloud, Bandcamp, … via yt-dlp). Drag and drop files
  or links onto the queue; it plays them in order, with skip and repeat, and is
  remembered between runs.
- Volume (0–200 %), a level meter, and a bitrate setting (64–256 kbit/s). The
  bitrate is capped to 70 % of the server's limit, because Murmur silently drops
  audio from clients that send close to the limit.
- Stops transmitting during silence, so the bot isn't always shown as talking.
- Generates a persistent client certificate in `~/.local/share/musicbot/`, so you
  can register the bot on the server and give it ACL rights.

## Requirements

Linux with PipeWire (pipewire-pulse) or PulseAudio, `pactl` and `parec`
(libpulse), `ffmpeg`, `openssl`, libopus, and Python ≥ 3.11. `yt-dlp` is
optional; without it only files and direct stream URLs play.

## Install & run

```sh
python -m venv --system-site-packages .venv   # reuses the distro's PySide6/numpy if installed
.venv/bin/pip install -e .
.venv/bin/musicbot                            # GUI
.venv/bin/musicbot-cli --list                 # headless: list sources
.venv/bin/musicbot-cli HOST --channel Music --source alsa_output.….monitor
.venv/bin/musicbot-cli HOST --play ~/Music/*.flac https://ice1.somafm.com/groovesalad-128-mp3
```

pymumble is pinned to an upstream git commit: its last PyPI release (1.6.1)
doesn't run on Python ≥ 3.12.

## Tests

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                               # unit tests; end-to-end tests skip

docker run --rm -d --name musicbot-test -e MUMBLE_CONFIG_AUTOBANATTEMPTS=0 \
  -p 127.0.0.1:64759:64738 mumblevoip/mumble-server
MUSICBOT_TEST_SERVER=127.0.0.1 MUSICBOT_TEST_PORT=64759 .venv/bin/pytest
docker stop musicbot-test
```

The end-to-end tests stream a test tone through a real server and check that a
second client receives it. Autoban is off because the tests reconnect quickly.

## Limitations

- Mono only (what pymumble sends).
- YouTube currently blocks yt-dlp from many connections ("Sign in to confirm
  you're not a bot") unless yt-dlp is given browser cookies; the app reports the
  error and skips the item.
- How a URL is played: a media file extension, or the server answering with an
  audio/stream content type, means ffmpeg plays it directly; anything else (a web
  page) goes through yt-dlp.
- No server certificate verification (pymumble doesn't verify; common with
  self-signed Mumble servers).
- Audio is sent over the TCP control channel (pymumble has no UDP voice), which
  adds a little latency on lossy links.
