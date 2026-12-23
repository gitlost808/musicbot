# musicbot

A small desktop app that streams a local audio source (any PipeWire/PulseAudio
input or output monitor) to a Mumble server as its own bot user.

- Pick a source: a mic or line-in, your whole desktop output, or a dedicated
  **Musicbot** virtual output that you route single apps into (button in the app,
  then move the app's playback to "Musicbot" in pavucontrol, qpwgraph or similar).
- Volume (0–200 %), a level meter, and a bitrate setting (64–256 kbit/s). The
  bitrate is capped to 70 % of the server's limit, because Murmur silently drops
  audio from clients that send close to the limit.
- Stops transmitting during silence, so the bot isn't always shown as talking.
- Generates a persistent client certificate in `~/.local/share/musicbot/`, so you
  can register the bot on the server and give it ACL rights.

## Requirements

Linux with PipeWire (pipewire-pulse) or PulseAudio, `pactl` and `parec`
(libpulse), `openssl`, libopus, and Python ≥ 3.11.

## Install & run

```sh
python -m venv --system-site-packages .venv   # reuses the distro's PySide6/numpy if installed
.venv/bin/pip install -e .
.venv/bin/musicbot                            # GUI
.venv/bin/musicbot-cli --list                 # headless: list sources
.venv/bin/musicbot-cli HOST --channel Music --source alsa_output.….monitor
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
- No server certificate verification (pymumble doesn't verify; common with
  self-signed Mumble servers).
- Audio is sent over the TCP control channel (pymumble has no UDP voice), which
  adds a little latency on lossy links.
