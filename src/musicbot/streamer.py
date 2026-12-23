"""Mumble side: connect as a bot user and push captured audio to the server."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

import pymumble_py3 as pymumble
from pymumble_py3.constants import (
    PYMUMBLE_AUDIO_PER_PACKET,
    PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
    PYMUMBLE_CONN_STATE_CONNECTED,
)
from pymumble_py3.soundoutput import SoundOutput

from musicbot.audio import Pacer, PcmProcess, SilenceGate, apply_gain

CONNECT_TIMEOUT_S = 15
# Drop queued audio beyond this to keep latency bounded if capture outpaces sending.
MAX_BUFFER_S = 0.2
# Murmur drops all audio from a client that sends near its max_bandwidth (measured:
# 72% of 558 kbit/s passes, 90% is dropped), so stay well below it.
SERVER_BANDWIDTH_HEADROOM = 0.7
DEFAULT_BITRATE_KBPS = 128


class State(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    STREAMING = "streaming"


@dataclass
class ServerConfig:
    host: str
    port: int = 64738
    username: str = "musicbot"
    password: str = ""
    channel: str = ""
    certfile: str | None = None
    keyfile: str | None = None
    tokens: list[str] = field(default_factory=list)
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS  # total outgoing, incl. protocol overhead


@dataclass(frozen=True)
class ChatMessage:
    sender: str
    session: int
    registered: bool  # sender has a registered account (name can't be spoofed)
    private: bool  # sent to the bot directly rather than to its channel
    html: str


def choose_bandwidth(wanted_kbps: int, server_max_bps: int | None) -> int:
    """Outgoing bandwidth in bit/s: what was asked for, capped below the server limit."""
    wanted = wanted_kbps * 1000
    if server_max_bps:
        return min(wanted, int(server_max_bps * SERVER_BANDWIDTH_HEADROOM))
    return wanted


class _SendOnlyClient(pymumble.Mumble):
    """pymumble client that sends audio without decoding or queueing incoming audio.

    Stock pymumble only creates its sound output when receive_sound is on, and
    then queues every other user's decoded audio forever unless the app drains it.
    """

    on_exit: Callable[[str | None], None] = lambda self, err: None

    def init_connection(self):
        super().init_connection()
        self.sound_output = SoundOutput(
            self, PYMUMBLE_AUDIO_PER_PACKET, self.bandwidth,
            stereo=self.stereo, opus_profile=self.get_codec_profile(),
        )

    def sound_received(self, message):
        pass

    def run(self):
        error = None
        try:
            super().run()
        except Exception as e:  # noqa: BLE001 - surface any failure to the UI
            error = str(e) or type(e).__name__
        finally:
            self.on_exit(error)


class Streamer:
    """Owns one Mumble connection and at most one audio input feeding it.

    Callbacks run on background threads; GUI code must marshal them itself.
    `connect()` must be called from a long-lived thread (e.g. the GUI thread):
    pymumble stops when the thread that created it exits.
    """

    def __init__(
        self,
        on_state: Callable[[State], None] = lambda s: None,
        on_message: Callable[[str], None] = lambda m: None,
        on_level: Callable[[float], None] = lambda p: None,
    ):
        self.on_state = on_state
        self.on_message = on_message
        self.on_level = on_level
        # Called as on_ended(input, error) when an input runs out by itself (not on stop).
        self.on_ended: Callable[[PcmProcess, str | None], None] = lambda i, e: None
        # Called (on pymumble's thread; don't block) for chat sent to the bot or its channel.
        self.on_chat: Callable[[ChatMessage], None] = lambda m: None
        self.gain = 1.0
        self._state = State.DISCONNECTED
        self._client: _SendOnlyClient | None = None
        self._input: PcmProcess | None = None
        self._pump: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> State:
        return self._state

    def _set_state(self, state: State) -> None:
        self._state = state
        self.on_state(state)

    # --- connection -----------------------------------------------------

    def connect(self, cfg: ServerConfig) -> None:
        if self._client:
            raise RuntimeError("already connected")
        client = _SendOnlyClient(
            cfg.host, cfg.username, port=cfg.port, password=cfg.password,
            certfile=cfg.certfile, keyfile=cfg.keyfile, reconnect=False,
            tokens=cfg.tokens,
        )
        client.set_application_string("musicbot")
        client.set_codec_profile("audio")
        client.on_exit = lambda err, c=client: self._on_client_exit(c, err)
        client.callbacks.set_callback(
            PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, lambda m, c=client: self._on_text(c, m)
        )
        self._client = client
        self._set_state(State.CONNECTING)
        self.on_message(f"Connecting to {cfg.host}:{cfg.port} as {cfg.username}…")
        client.start()
        threading.Thread(target=self._await_ready, args=(client, cfg), daemon=True).start()

    def _await_ready(self, client: _SendOnlyClient, cfg: ServerConfig) -> None:
        if not client.ready_lock.acquire(timeout=CONNECT_TIMEOUT_S):
            self.on_message("Connection timed out")
            self.disconnect()
            return
        client.ready_lock.release()
        if client is not self._client or client.connected != PYMUMBLE_CONN_STATE_CONNECTED:
            return  # failure is reported by _on_client_exit
        client.set_bandwidth(choose_bandwidth(cfg.bitrate_kbps, client.server_max_bandwidth))
        limit = client.server_max_bandwidth
        opus_kbps = (client.sound_output.encoder.bitrate // 1000) if client.sound_output.encoder else "?"
        self.on_message(
            f"Connected; sending Opus at {opus_kbps} kbit/s"
            + (f" (server limit {limit // 1000} kbit/s)" if limit else "")
        )
        if cfg.channel:
            self._join_channel(client, cfg.channel)
        self._set_state(State.CONNECTED)

    def _join_channel(self, client: _SendOnlyClient, path: str) -> None:
        parts = [p for p in path.split("/") if p]
        try:
            channel = (
                client.channels.find_by_tree(parts) if len(parts) > 1
                else client.channels.find_by_name(parts[0])
            )
            channel.move_in()
            self.on_message(f"Joined channel {path}")
        except Exception:  # noqa: BLE001 - pymumble raises several error types here
            self.on_message(f"Channel {path!r} not found; staying in the root channel")

    def _on_text(self, client: _SendOnlyClient, message) -> None:
        user = client.users.get(message.actor)
        if user is None:  # server messages have no actor
            return
        self.on_chat(ChatMessage(
            sender=user.get("name", "?"), session=message.actor,
            registered="user_id" in user,
            private=bool(message.session) and not message.channel_id and not message.tree_id,
            html=message.message,
        ))

    def reply(self, to: ChatMessage, html: str) -> None:
        """Answer privately if `to` was private, else in the bot's channel."""
        if to.private:
            self.send_private(to.session, html)
        else:
            self.say(html)

    def say(self, html: str) -> None:
        client = self._client
        if client and self._state in (State.CONNECTED, State.STREAMING):
            try:
                client.my_channel().send_text_message(html)
            except Exception as e:  # noqa: BLE001 - e.g. message too long
                self.on_message(f"Could not send chat message: {e}")

    def send_private(self, session: int, html: str) -> None:
        client = self._client
        user = client.users.get(session) if client else None
        if user is not None:
            try:
                user.send_text_message(html)
            except Exception as e:  # noqa: BLE001
                self.on_message(f"Could not send chat message: {e}")

    def set_comment(self, html: str) -> None:
        """Set the bot's user comment (shown in its profile in Mumble)."""
        client = self._client
        if client and client.users.myself:
            client.users.myself.comment(html)

    def _on_client_exit(self, client: _SendOnlyClient, error: str | None) -> None:
        with self._lock:
            if client is not self._client:
                return
            self._client = None
        self._stop_input()
        self.on_message(f"Disconnected: {error}" if error else "Disconnected")
        self._set_state(State.DISCONNECTED)

    def disconnect(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        self._stop_input()
        if client:
            try:
                client.stop()
            except Exception:  # noqa: BLE001 - socket may never have opened
                client.exit = True
            self.on_message("Disconnected")
        self._set_state(State.DISCONNECTED)

    # --- streaming ------------------------------------------------------

    def start_stream(self, audio: PcmProcess) -> None:
        """Start sending `audio`, replacing whatever is playing."""
        if self._state not in (State.CONNECTED, State.STREAMING):
            raise RuntimeError("connect first")
        self._stop_input()
        audio.start()
        self._input = audio
        self._pump = threading.Thread(target=self._pump_audio, args=(audio,), daemon=True)
        self._pump.start()
        self.on_message(f"Playing {audio.label}")
        self._set_state(State.STREAMING)

    @property
    def current_input(self) -> PcmProcess | None:
        return self._input

    def stop_stream(self) -> None:
        self._stop_input()
        if self._client and self._state is State.STREAMING:
            self._set_state(State.CONNECTED)

    def _stop_input(self) -> None:
        audio, self._input = self._input, None
        if audio:
            audio.stop()
        self.on_level(0.0)

    def _pump_audio(self, audio: PcmProcess) -> None:
        gate = SilenceGate()
        pacer = Pacer() if audio.needs_pacing else None
        for frame in audio.frames():
            client = self._client
            if audio is not self._input or client is None:
                return
            if pacer:
                pacer.wait()
            frame, peak = apply_gain(frame, self.gain)
            self.on_level(peak)
            if not gate.should_send(peak):
                continue
            out = client.sound_output
            if out.get_buffer_size() > MAX_BUFFER_S:
                out.clear_buffer()
            out.add_sound(frame)
        if audio is self._input:  # ran out by itself
            error = audio.error()
            if error:
                self.on_message(f"{audio.label}: {error}")
            self.stop_stream()
            self.on_ended(audio, error)
