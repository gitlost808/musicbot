"""Headless bot for a server: stays connected, plays files/URLs, controlled from Mumble chat."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import queue
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from musicbot.certs import data_dir as default_data_dir
from musicbot.certs import ensure_certificate
from musicbot.commands import Library, UnsafeUrlError, check_public_url, parse_command
from musicbot.media import QueueItem, is_url
from musicbot.playlist import Playlist
from musicbot.streamer import DEFAULT_BITRATE_KBPS, ChatMessage, ServerConfig, State, Streamer

log = logging.getLogger("musicbot")

RECONNECT_MIN_S = 5
RECONNECT_MAX_S = 60
QUEUE_LIST_LIMIT = 15
SEARCH_LIMIT = 10
# Commands anyone may use even when an admin list is set.
READ_ONLY = {"help", "now", "queue", "search"}

HELP = """<b>musicbot</b> commands:<br>
!play &lt;url or search&gt; — queue a URL or a file from the library (plays now if idle)<br>
!play — start / resume the queue<br>
!skip · !stop · !clear · !remove &lt;n&gt;<br>
!queue · !now · !search &lt;words&gt;<br>
!volume [0–200] · !repeat [on|off]"""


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
        self.library = Library(opts.library)
        self.streamer = Streamer(on_state=self._on_state, on_message=log.info)
        self.streamer.on_chat = self._on_chat
        self.playlist = Playlist(self.streamer, on_change=self._save)
        self._state_file = opts.data_dir / "state.json"
        self._save_lock = threading.Lock()
        self._loading = True
        self._load()
        self._loading = False

        self._stop = threading.Event()
        self._disconnected = threading.Event()
        self._fresh_connection = False
        self._commands: queue.Queue[ChatMessage] = queue.Queue()
        threading.Thread(target=self._command_worker, daemon=True).start()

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

    def _on_chat(self, message: ChatMessage) -> None:
        self._commands.put(message)  # handled off pymumble's thread

    def _command_worker(self) -> None:
        while True:
            message = self._commands.get()
            parsed = parse_command(message.html, self.opts.prefix)
            if not parsed:
                continue
            name, arg = parsed
            log.info("%s: %s%s %s", message.sender, self.opts.prefix, name, arg)
            try:
                reply = self.handle(name, arg, message)
            except Exception:  # noqa: BLE001 - never let one command kill the worker
                log.exception("Command failed")
                reply = "Something went wrong."
            if reply:
                self.streamer.reply(message, reply)

    def handle(self, name: str, arg: str, sender: ChatMessage) -> str | None:
        """Run a command; returns the reply as Mumble HTML."""
        handler = getattr(self, f"cmd_{name}", None)
        if handler is None:
            return f"Unknown command. Send {self.opts.prefix}help"
        if self.opts.admins and name not in READ_ONLY:
            if not (sender.registered and sender.sender in self.opts.admins):
                return "Sorry, only registered admins can control me."
        return handler(arg)

    def cmd_help(self, arg: str) -> str:
        return HELP.replace("!", html.escape(self.opts.prefix))

    def cmd_play(self, arg: str) -> str:
        if not arg:
            p = self.playlist
            if p.playing:
                return "Already playing."
            if not p.items:
                return "The queue is empty."
            index = p.resume_index if p.resume_index is not None else 0
            p.play(index)
            return f"Playing {self._title(index)}"
        if is_url(arg):
            if not self.opts.allow_private_urls:
                try:
                    check_public_url(arg)
                except UnsafeUrlError as e:
                    return f"Refused: {html.escape(str(e))}"
            item, extra = QueueItem(arg), ""
        else:
            matches = self.library.search(arg)
            if not matches:
                return "No URL or library file matches that." if self.library.root else \
                    "That's not a URL (and no music library is configured)."
            path = matches[0]
            item = QueueItem(str(path), title=self.library.relative(path).rsplit(".", 1)[0])
            extra = f" ({len(matches) - 1} more matches: {self.opts.prefix}search)" if len(matches) > 1 else ""
        index, started = self.playlist.enqueue(item)
        title = html.escape(item.title)
        return (f"Playing {title}" if started else f"Queued #{index + 1}: {title}") + extra

    def cmd_skip(self, arg: str) -> str:
        if not self.playlist.playing:
            return "Nothing is playing."
        self.playlist.next()
        return "Skipped."

    def cmd_stop(self, arg: str) -> str:
        self.playlist.stop()
        return "Stopped."

    def cmd_clear(self, arg: str) -> str:
        self.playlist.clear()
        return "Queue cleared."

    def cmd_remove(self, arg: str) -> str:
        try:
            index = int(arg) - 1
        except ValueError:
            return f"Usage: {self.opts.prefix}remove &lt;number from {self.opts.prefix}queue&gt;"
        if not 0 <= index < len(self.playlist.items):
            return "No such entry."
        title = self._title(index)
        self.playlist.remove(index)
        return f"Removed {title}"

    def cmd_queue(self, arg: str) -> str:
        items = self.playlist.items
        if not items:
            return "The queue is empty."
        rows = []
        for i, item in enumerate(items[:QUEUE_LIST_LIMIT]):
            title = html.escape(item.title)
            rows.append(f"<b>▶ {i + 1}. {title}</b>" if i == self.playlist.current else f"{i + 1}. {title}")
        if len(items) > QUEUE_LIST_LIMIT:
            rows.append(f"… and {len(items) - QUEUE_LIST_LIMIT} more")
        flags = " (repeat on)" if self.playlist.repeat else ""
        return f"Queue{flags}:<br>" + "<br>".join(rows)

    def cmd_now(self, arg: str) -> str:
        audio = self.streamer.current_input
        return f"Playing {html.escape(audio.label)}" if audio else "Nothing is playing."

    def cmd_search(self, arg: str) -> str:
        if not self.library.root:
            return "No music library is configured."
        if not arg:
            return f"Usage: {self.opts.prefix}search &lt;words&gt;"
        matches = self.library.search(arg)
        if not matches:
            return "No matches."
        rows = [html.escape(self.library.relative(m)) for m in matches[:SEARCH_LIMIT]]
        more = f"<br>… and {len(matches) - SEARCH_LIMIT} more" if len(matches) > SEARCH_LIMIT else ""
        return "<br>".join(rows) + more

    def cmd_volume(self, arg: str) -> str:
        if arg:
            try:
                value = int(arg.rstrip("%"))
            except ValueError:
                return f"Usage: {self.opts.prefix}volume [0–200]"
            self.streamer.gain = max(0, min(value, 200)) / 100
            self._save()
        return f"Volume {round(self.streamer.gain * 100)}%"

    def cmd_repeat(self, arg: str) -> str:
        if arg.lower() in ("on", "off"):
            self.playlist.repeat = arg.lower() == "on"
        elif arg:
            return f"Usage: {self.opts.prefix}repeat [on|off]"
        else:
            self.playlist.repeat = not self.playlist.repeat
        self._save()
        return f"Repeat {'on' if self.playlist.repeat else 'off'}"

    def _title(self, index: int) -> str:
        return html.escape(self.playlist.items[index].title)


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
