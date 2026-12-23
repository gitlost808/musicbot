"""A play queue of files and URLs that feeds a Streamer, advancing on its own."""

from __future__ import annotations

import threading
from typing import Callable

from musicbot.audio import PcmProcess
from musicbot.media import QueueItem, ResolveError, resolve
from musicbot.streamer import State, Streamer


class Playlist:
    """Callbacks (on_change) run on background threads, like Streamer's."""

    def __init__(
        self,
        streamer: Streamer,
        on_change: Callable[[], None] = lambda: None,
        resolver: Callable[[QueueItem], PcmProcess] = resolve,
    ):
        self.streamer = streamer
        self.on_change = on_change
        self.resolver = resolver  # replaceable, e.g. to change yt-dlp options
        self.items: list[QueueItem] = []
        self.current: int | None = None  # index being played (or resolved)
        self.repeat = False
        self.resume_index: int | None = None  # what interrupt() stopped, for resume()
        self._input: PcmProcess | None = None
        self._failures = 0  # consecutive items that failed to play
        self._generation = 0  # bumped on every play/stop so stale resolves are dropped
        self._lock = threading.RLock()
        streamer.on_ended = self._on_ended

    @property
    def playing(self) -> bool:
        return self.current is not None

    def add(self, item: QueueItem) -> None:
        with self._lock:
            self.items.append(item)
        self.on_change()

    def enqueue(self, item: QueueItem, autostart: bool = True) -> tuple[int, bool]:
        """Add an item; start it if nothing is playing (and autostart). Returns (index, started)."""
        with self._lock:
            self.items.append(item)
            index = len(self.items) - 1
            start = autostart and self.current is None
        if start:
            self.play(index)
        else:
            self.on_change()
        return index, start

    def interrupt(self) -> None:
        """Stop because the connection went away, remembering what was playing."""
        with self._lock:
            self.resume_index = self.current
            self._stop_locked()
        self.on_change()

    def resume(self) -> bool:
        """Restart what interrupt() stopped. Returns whether anything was resumed."""
        with self._lock:
            index, self.resume_index = self.resume_index, None
        if index is None or index >= len(self.items):
            return False
        self.play(index)
        return True

    def remove(self, index: int) -> None:
        with self._lock:
            if not 0 <= index < len(self.items):
                return
            del self.items[index]
            self.resume_index = None
            if self.current is not None:
                if index == self.current:
                    self._stop_locked()
                elif index < self.current:
                    self.current -= 1
        self.on_change()

    def clear(self) -> None:
        with self._lock:
            self._stop_locked()
            self.resume_index = None
            self.items.clear()
        self.on_change()

    def play(self, index: int = 0) -> None:
        """Play items[index] (resolving URLs in the background), then the rest."""
        with self._lock:
            if not 0 <= index < len(self.items):
                return
            self._generation += 1
            generation, item = self._generation, self.items[index]
            self.current = index
        self.on_change()
        threading.Thread(target=self._start, args=(generation, item), daemon=True).start()

    def next(self) -> None:
        with self._lock:
            index = self._next_index()
        if index is None:
            self.stop()
        else:
            self.play(index)

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()
        self.on_change()

    def _stop_locked(self) -> None:
        self._generation += 1
        self.current = None
        audio, self._input = self._input, None
        if audio is not None and self.streamer.current_input is audio:
            self.streamer.stop_stream()

    def _next_index(self) -> int | None:
        if self.current is None or not self.items:
            return None
        index = self.current + 1
        if index < len(self.items):
            return index
        return 0 if self.repeat else None

    def _start(self, generation: int, item: QueueItem) -> None:
        if item.location.startswith(("http://", "https://")):
            self.streamer.on_message(f"Opening {item.location}…")
        try:
            audio, error = self.resolver(item), None
        except ResolveError as e:
            audio, error = None, str(e)
        with self._lock:
            if generation != self._generation:
                return  # user picked something else meanwhile
            if self.streamer.state not in (State.CONNECTED, State.STREAMING):
                self.streamer.on_message("Not connected")
                self._stop_locked()
            elif audio is not None:
                try:
                    self.streamer.start_stream(audio)
                    self._input = audio
                except OSError as e:
                    error = f"could not start ffmpeg: {e}"
        self.on_change()  # also shows a title the resolver filled in
        if error:
            self._failed(item, error)

    def _on_ended(self, audio: PcmProcess, error: str | None) -> None:
        with self._lock:
            if audio is not self._input:
                return  # not ours (e.g. PC audio capture)
            self._input = None
            item = self.items[self.current] if self.current is not None else None
        if error and item:
            self._failed(item, error)
        else:
            self._failures = 0
            self.next()

    def _failed(self, item: QueueItem, error: str) -> None:
        self.streamer.on_message(f"Skipping {item.title}: {error}")
        self._failures += 1
        if self._failures >= len(self.items):  # everything failed: don't spin
            self._failures = 0
            self.streamer.on_message("Nothing in the queue could be played")
            self.stop()
        else:
            self.next()
