"""Headless bot for a server: stays connected, plays files/URLs, controlled from Mumble chat."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from musicbot.certs import data_dir as default_data_dir
from musicbot.certs import ensure_certificate
from musicbot.chat import ChatControl
from musicbot.commands import Library
from musicbot.media import QueueItem
from musicbot.playlist import Playlist
from musicbot.streamer import DEFAULT_BITRATE_KBPS, ServerConfig, State, Streamer

log = logging.getLogger("musicbot")

RECONNECT_MIN_S = 5
RECONNECT_MAX_S = 60


@dataclass
class BotOptions:
    data_dir: Path
    library: Path | None = None
    admins: set[str] = field(default_factory=set)  # registered user names; empty = everyone
    allow_private_urls: bool = False
    prefix: str = "!"


class Bot:
    def __init__(self, cfg: ServerConfig, opts: BotOptions):
        self.cfg = cfg
        self.opts = opts
        self.streamer = Streamer(on_state=self._on_state, on_message=log.info)
        self.playlist = Playlist(self.streamer, on_change=self._save)
        self.chat = ChatControl(
            self.streamer, self.playlist, library=Library(opts.library), admins=opts.admins,
            allow_private_urls=opts.allow_private_urls, prefix=opts.prefix, on_settings=self._save,
        )
        self._state_file = opts.data_dir / "state.json"
        self._save_lock = threading.Lock()
        self._loading = True
        self._load()
        self._loading = False

        self._stop = threading.Event()
        self._disconnected = threading.Event()
        self._fresh_connection = False

    # --- lifecycle ------------------------------------------------------

    def run(self) -> None:
        """Connect and keep reconnecting until stop(). Call from the main thread."""
        delay = RECONNECT_MIN_S
        while not self._stop.is_set():
            self._disconnected.clear()
            self._fresh_connection = True
            connected_at = time.monotonic()
            self.streamer.connect(self.cfg)
            while not self._disconnected.wait(0.5):
                if self._stop.is_set():
                    break
            if self._stop.is_set():
                break
            if time.monotonic() - connected_at > RECONNECT_MAX_S:
                delay = RECONNECT_MIN_S  # it was up for a while: retry quickly
            log.info("Reconnecting in %d s", delay)
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, RECONNECT_MAX_S)
        if self.playlist.playing:  # remember the track for the next start
            self.playlist.interrupt()
        self.streamer.disconnect()
        self._save()

    def stop(self) -> None:
        self._stop.set()

    def _on_state(self, state: State) -> None:
        if state is State.CONNECTED and self._fresh_connection:
            self._fresh_connection = False
            self.streamer.set_comment(f"I play music. Send <b>{self.opts.prefix}help</b>")
            if self.playlist.resume():
                log.info("Resuming the queue")
        elif state is State.DISCONNECTED:
            if self.playlist.playing:
                self.playlist.interrupt()
            self._disconnected.set()

    # --- persistence ----------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads(self._state_file.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("Ignoring unreadable %s: %s", self._state_file, e)
            return
        for entry in data.get("queue", []):
            self.playlist.add(QueueItem(entry["location"], entry.get("title", "")))
        self.playlist.repeat = bool(data.get("repeat", False))
        self.streamer.gain = float(data.get("volume", 100)) / 100
        current = data.get("current")
        if isinstance(current, int) and 0 <= current < len(self.playlist.items):
            self.playlist.resume_index = current

    def _save(self) -> None:
        if self._loading:
            return
        p = self.playlist
        with self._save_lock:  # snapshot under the lock, or an older snapshot could be written last
            current = p.current if p.current is not None else p.resume_index
            data = {
                "queue": [{"location": i.location, "title": i.title} for i in p.items],
                "current": current,
                "repeat": p.repeat,
                "volume": round(self.streamer.gain * 100),
            }
            self.opts.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(self._state_file)

    # --- chat commands --------------------------------------------------


def _env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(f"MUSICBOT_{name}", default)


def main() -> None:
    p = argparse.ArgumentParser(
        description="Headless Mumble music bot controlled by chat commands. "
                    "Every option can also be set as MUSICBOT_<NAME> in the environment; "
                    "the server password only that way (MUSICBOT_PASSWORD).",
    )
    p.add_argument("--host", default=_env("HOST"))
    p.add_argument("--port", type=int, default=int(_env("PORT", "64738")))
    p.add_argument("--user", default=_env("USER", "musicbot"))
    p.add_argument("--channel", default=_env("CHANNEL", ""))
    p.add_argument("--bitrate", type=int, default=int(_env("BITRATE", str(DEFAULT_BITRATE_KBPS))))
    p.add_argument("--library", type=Path, default=_env("LIBRARY"),
                   help="directory of music files that !play/!search can find")
    p.add_argument("--data-dir", type=Path, default=Path(_env("DATA_DIR", str(default_data_dir()))),
                   help="certificate and saved queue")
    p.add_argument("--admins", default=_env("ADMINS", ""),
                   help="comma-separated registered user names allowed to control the bot "
                        "(default: everyone)")
    p.add_argument("--allow-private-urls", action="store_true",
                   default=_env("ALLOW_PRIVATE_URLS", "") in ("1", "true", "yes"),
                   help="let chat users play URLs on local/private networks")
    p.add_argument("--prefix", default=_env("PREFIX", "!"))
    args = p.parse_args()
    if not args.host:
        p.error("--host (or MUSICBOT_HOST) is required")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("PyMumble").setLevel(logging.WARNING)

    cert, key = ensure_certificate(args.data_dir)
    cfg = ServerConfig(
        host=args.host, port=args.port, username=args.user, channel=args.channel,
        password=_env("PASSWORD", "") or "", certfile=str(cert), keyfile=str(key),
        bitrate_kbps=args.bitrate,
    )
    opts = BotOptions(
        data_dir=args.data_dir, library=args.library,
        admins={a.strip() for a in args.admins.split(",") if a.strip()},
        allow_private_urls=args.allow_private_urls, prefix=args.prefix,
    )
    bot = Bot(cfg, opts)
    signal.signal(signal.SIGINT, lambda *_: bot.stop())
    signal.signal(signal.SIGTERM, lambda *_: bot.stop())
    bot.run()


if __name__ == "__main__":
    main()
