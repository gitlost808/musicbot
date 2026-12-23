"""End-to-end against a real Mumble server.

Run with a server listening, e.g.:
    docker run --rm -d --name musicbot-test -p 64738:64738 -p 64738:64738/udp mumblevoip/mumble-server
    MUSICBOT_TEST_SERVER=localhost pytest tests/test_e2e.py
"""

import os
import threading
import time

import numpy as np
import pymumble_py3 as pymumble
import pytest
from pymumble_py3.constants import PYMUMBLE_CLBK_SOUNDRECEIVED

from musicbot.audio import FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE
from musicbot.certs import ensure_certificate
from musicbot.streamer import ServerConfig, State, Streamer

HOST = os.environ.get("MUSICBOT_TEST_SERVER")
PORT = int(os.environ.get("MUSICBOT_TEST_PORT", "64738"))
pytestmark = pytest.mark.skipif(not HOST, reason="MUSICBOT_TEST_SERVER not set")


class SineCapture:
    """Stands in for parec: a 440 Hz tone at real-time pace."""

    def __init__(self, source_name, seconds=3.0):
        self.seconds = seconds
        self.stopped = False

    def start(self):
        pass

    def frames(self):
        t = np.arange(FRAME_SAMPLES) / SAMPLE_RATE
        for i in range(int(self.seconds * 1000 / FRAME_MS)):
            if self.stopped:
                return
            phase = i * FRAME_SAMPLES / SAMPLE_RATE
            yield (np.sin(2 * np.pi * 440 * (t + phase)) * 10000).astype(np.int16).tobytes()
            time.sleep(FRAME_MS / 1000)

    def error(self):
        return None

    def stop(self):
        self.stopped = True


def _wait(predicate, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_listener_receives_streamed_audio(tmp_path):
    listener = pymumble.Mumble(HOST, "listener", port=PORT, reconnect=False)
    listener.set_receive_sound(True)
    received = []
    listener.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, lambda user, chunk: received.append((user["name"], chunk.pcm)))
    listener.start()
    listener.is_ready()

    states = []
    cert, key = ensure_certificate(tmp_path)
    streamer = Streamer(on_state=states.append, on_message=print, capture_factory=SineCapture)
    streamer.connect(ServerConfig(host=HOST, port=PORT, username="musicbot-test", certfile=str(cert), keyfile=str(key)))
    try:
        assert _wait(lambda: streamer.state is State.CONNECTED), states
        streamer.start_stream("sine")
        assert _wait(lambda: len(received) > 50, timeout=10), f"got {len(received)} chunks"
        assert {name for name, _ in received} == {"musicbot-test"}
        pcm = np.frombuffer(b"".join(p for _, p in received), dtype=np.int16)
        assert np.abs(pcm).max() > 3000  # an actual tone, not silence
        # the fake source runs dry after 3 s; the streamer should drop back to CONNECTED
        assert _wait(lambda: streamer.state is State.CONNECTED, timeout=6)
    finally:
        streamer.disconnect()
        listener.stop()
    assert streamer.state is State.DISCONNECTED


def test_bad_server_reports_disconnect():
    states, messages = [], []
    streamer = Streamer(on_state=states.append, on_message=messages.append)
    streamer.connect(ServerConfig(host=HOST, port=1))
    assert _wait(lambda: streamer.state is State.DISCONNECTED and len(states) >= 2)
    assert any(m.startswith("Disconnected") for m in messages), messages


def test_audio_passes_at_highest_offered_bitrate(tmp_path):
    """Bitrates near the server limit get dropped silently; the cap must prevent that."""
    listener = pymumble.Mumble(HOST, "listener2", port=PORT, reconnect=False)
    listener.set_receive_sound(True)
    received = []
    listener.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, lambda user, chunk: received.append(1))
    listener.start()
    listener.is_ready()
    streamer = Streamer(on_message=print, capture_factory=SineCapture)
    streamer.connect(ServerConfig(host=HOST, port=PORT, username="musicbot-hi", bitrate_kbps=10_000))
    try:
        assert _wait(lambda: streamer.state is State.CONNECTED)
        streamer.start_stream("sine")
        assert _wait(lambda: len(received) > 50, timeout=10), f"got {len(received)} chunks"
    finally:
        streamer.disconnect()
        listener.stop()
