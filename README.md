# musicbot

A Mumble music bot. Run it as a **desktop app** on your PC, or **headless on a
server**, where people control it from Mumble chat.

Desktop app: plays audio into a Mumble server as its own bot user:

- **PC audio**: a single **application** (e.g. Firefox: all its tabs, including
  ones that start playing later; you keep hearing it as usual), any
  PipeWire/PulseAudio source (a mic or line-in, or everything you hear via an
  output's monitor), or a **Musicbot** virtual output you route apps into
  (button in the app, then move the app's playback to "Musicbot" in pavucontrol).
- **Files & URLs**: a play queue of local files, internet radio / direct stream
  URLs, and page URLs (SoundCloud, Bandcamp, … via yt-dlp). Drag and drop files
  or links onto the queue; it plays them in order, with skip and repeat, and is
  remembered between runs.
- **Chat commands** (optional, on by default): people in the bot's channel can
  use the same `!play`/`!skip`/`!queue`/… commands as in server mode, optionally
  limited to listed registered users. While PC audio is being streamed, `!play`
  only queues, so nobody can cut it off from chat.
- Volume (0–200 %), a level meter, and a bitrate setting (64–256 kbit/s). The
  bitrate is capped to 70 % of the server's limit, because Murmur silently drops
  audio from clients that send close to the limit.
- Stops transmitting during silence, so the bot isn't always shown as talking.
- Generates a persistent client certificate in `~/.local/share/musicbot/`, so you
  can register the bot on the server and give it ACL rights.

## Requirements

Linux with PipeWire (pipewire-pulse) or PulseAudio, `pactl` and `parec`
(libpulse), `pw-dump`/`pw-record`/`pw-link` for app capture (PipeWire only), `ffmpeg`, `openssl`, libopus, and Python ≥ 3.11. `yt-dlp` is
optional; without it only files and direct stream URLs play.

## Install & run

```sh
python -m venv --system-site-packages .venv   # reuses the distro's PySide6/numpy if installed
.venv/bin/pip install -e '.[gui]'             # just `.` for CLI/server only
.venv/bin/musicbot                            # GUI
.venv/bin/musicbot-cli --list                 # headless: list sources
.venv/bin/musicbot-cli HOST --channel Music --source app:Firefox
.venv/bin/musicbot-cli HOST --play ~/Music/*.flac https://ice1.somafm.com/groovesalad-128-mp3
```

pymumble is pinned to an upstream git commit: its last PyPI release (1.6.1)
doesn't run on Python ≥ 3.12.

## Server mode

`musicbot-server` stays connected (reconnecting with backoff), plays files and
URLs, and takes commands in its channel or by private message:

```text
!play <url or search>   queue a URL or a library file (plays now if idle)
!play                   start / resume the queue
!skip  !stop  !clear  !remove <n>
!queue  !now  !search <words>
!volume [0–200]  !repeat [on|off]  !help
```

The queue, current track, volume and repeat setting are saved in the data
directory and resumed after a restart or reconnect. Searches match all words
against paths under the music library.

### Docker

```sh
docker build -t musicbot .
docker run -d --name musicbot --restart unless-stopped \
  -v musicbot-data:/data -v /srv/music:/music:ro \
  -e MUSICBOT_HOST=mumble.example.org -e MUSICBOT_CHANNEL=Music \
  -e MUSICBOT_PASSWORD=… -e MUSICBOT_ADMINS=alice,bob \
  musicbot
```

| Variable | Default | |
|---|---|---|
| `MUSICBOT_HOST` | – (required) | Mumble server |
| `MUSICBOT_PORT` | 64738 | |
| `MUSICBOT_USER` | musicbot | bot's user name |
| `MUSICBOT_PASSWORD` | – | server password (environment only, never a flag) |
| `MUSICBOT_CHANNEL` | root | channel name or `Parent/Child` path |
| `MUSICBOT_BITRATE` | 128 | kbit/s, capped below the server limit |
| `MUSICBOT_LIBRARY` | /music in Docker | directory `!play`/`!search` look in |
| `MUSICBOT_DATA_DIR` | /data in Docker | client certificate + saved queue |
| `MUSICBOT_ADMINS` | everyone | registered user names allowed to control it |
| `MUSICBOT_ALLOW_PRIVATE_URLS` | off | allow URLs on local/private networks |
| `MUSICBOT_PREFIX` | `!` | command prefix |

Each also exists as a flag (`musicbot-server --help`). Rebuild the image now and
then: yt-dlp is installed at its latest version and needs updates as sites change.

### Security

- With `MUSICBOT_ADMINS` set, only **registered** users with those names may
  control the bot; anyone can still use `!queue`, `!now`, `!search`, `!help`.
  Without it, anyone who can message the bot controls it.
- URLs that resolve to loopback/private/link-local addresses are refused, so
  chat users can't make the bot fetch services on its own host or network. ffmpeg
  is limited to network protocols for URLs, so a web playlist can't make it read
  local files. A public server that redirects to a private address isn't caught.
- `!play` with words only searches the library; chat users can't name arbitrary
  file paths.
- The bot keeps its certificate in the data volume, so you can register it on the
  Mumble server and grant it rights by ACL.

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
- YouTube blocks yt-dlp from many connections ("Sign in to confirm you're not
  a bot") unless it has browser cookies. The desktop app lets yt-dlp read your
  browser's cookies (Files & URLs tab, default Firefox; `--cookies-from-browser`
  in the CLI) and falls back to none if they can't be read. Server mode uses no
  cookies.
- How a URL is played: a media file extension, or the server answering with an
  audio/stream content type, means ffmpeg plays it directly; anything else (a web
  page) goes through yt-dlp.
- No server certificate verification (pymumble doesn't verify; common with
  self-signed Mumble servers).
- After a reconnect or restart the current track starts again from the beginning.
- The bot sets its user comment to "Send !help", but on a stock mumble-server
  the comment didn't show for an unregistered bot in testing (no error either).
- Audio is sent over the TCP control channel (pymumble has no UDP voice), which
  adds a little latency on lossy links.
