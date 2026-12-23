"""Mumble chat commands (`!play`, `!skip`, …) controlling a Streamer and Playlist.

Used by the headless server and, optionally, the desktop app.
"""

from __future__ import annotations

import html
import logging
import queue
import threading
from typing import Callable

from musicbot.commands import Library, UnsafeUrlError, check_public_url, parse_command
from musicbot.media import QueueItem, is_url
from musicbot.playlist import Playlist
from musicbot.streamer import ChatMessage, Streamer

log = logging.getLogger("musicbot")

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


class ChatControl:
    """Answers chat commands sent to the bot or its channel."""

    def __init__(
        self,
        streamer: Streamer,
        playlist: Playlist,
        library: Library | None = None,
        admins: set[str] | None = None,  # registered user names; empty = everyone
        allow_private_urls: bool = False,
        prefix: str = "!",
        on_settings: Callable[[], None] = lambda: None,  # volume/repeat changed by chat
        may_autostart: Callable[[], bool] = lambda: True,  # may !play start the queue now?
    ):
        self.streamer = streamer
        self.playlist = playlist
        self.library = library or Library(None)
        self.admins = admins or set()
        self.allow_private_urls = allow_private_urls
        self.prefix = prefix
        self.on_settings = on_settings
        self.may_autostart = may_autostart
        self.enabled = True
        self._commands: queue.Queue[ChatMessage] = queue.Queue()
        threading.Thread(target=self._command_worker, daemon=True).start()
        streamer.on_chat = self._on_chat

    def _on_chat(self, message: ChatMessage) -> None:
        if self.enabled:
            self._commands.put(message)  # handled off pymumble's thread

    def _command_worker(self) -> None:
        while True:
            message = self._commands.get()
            parsed = parse_command(message.html, self.prefix)
            if not parsed:
                continue
            name, arg = parsed
            log.info("%s: %s%s %s", message.sender, self.prefix, name, arg)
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
            return f"Unknown command. Send {self.prefix}help"
        if self.admins and name not in READ_ONLY:
            if not (sender.registered and sender.sender in self.admins):
                return "Sorry, only registered admins can control me."
        return handler(arg)

    def cmd_help(self, arg: str) -> str:
        return HELP.replace("!", html.escape(self.prefix))

    def cmd_play(self, arg: str) -> str:
        if not arg:
            p = self.playlist
            if p.playing:
                return "Already playing."
            if not p.items:
                return "The queue is empty."
            if not self.may_autostart():
                return "PC audio is being streamed right now; the queue can't start."
            index = p.resume_index if p.resume_index is not None else 0
            p.play(index)
            return f"Playing {self._title(index)}"
        if is_url(arg):
            if not self.allow_private_urls:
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
            extra = f" ({len(matches) - 1} more matches: {self.prefix}search)" if len(matches) > 1 else ""
        index, started = self.playlist.enqueue(item, autostart=self.may_autostart())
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
            return f"Usage: {self.prefix}remove &lt;number from {self.prefix}queue&gt;"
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
            return f"Usage: {self.prefix}search &lt;words&gt;"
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
                return f"Usage: {self.prefix}volume [0–200]"
            self.streamer.gain = max(0, min(value, 200)) / 100
            self.on_settings()
        return f"Volume {round(self.streamer.gain * 100)}%"

    def cmd_repeat(self, arg: str) -> str:
        if arg.lower() in ("on", "off"):
            self.playlist.repeat = arg.lower() == "on"
        elif arg:
            return f"Usage: {self.prefix}repeat [on|off]"
        else:
            self.playlist.repeat = not self.playlist.repeat
        self.on_settings()
        return f"Repeat {'on' if self.playlist.repeat else 'off'}"

    def _title(self, index: int) -> str:
        return html.escape(self.playlist.items[index].title)
