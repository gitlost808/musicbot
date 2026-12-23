"""End-to-end against a real Mumble server.

Run with a server listening, e.g.:
    docker run --rm -d --name musicbot-test -p 64738:64738 -p 64738:64738/udp mumblevoip/mumble-server
    MUSICBOT_TEST_SERVER=localhost pytest tests/test_e2e.py
"""

import functools
import json
import http.server
import os
import subprocess
import threading
import time

import numpy as np
import pymumble_py3 as pymumble
import pytest
from pymumble_py3.constants import PYMUMBLE_CLBK_SOUNDRECEIVED

from musicbot.audio import FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE
from musicbot.certs import ensure_certificate
from musicbot.media import QueueItem
from musicbot.playlist import Playlist
from musicbot.streamer import ServerConfig, State, Streamer

HOST = os.environ.get("MUSICBOT_TEST_SERVER")
PORT = int(os.environ.get("MUSICBOT_TEST_PORT", "64738"))
pytestmark = pytest.mark.skipif(not HOST, reason="MUSICBOT_TEST_SERVER not set")


class SineCapture:
    """Stands in for parec: a 440 Hz tone at real-time pace."""

    needs_pacing = False
    label = "sine"

    def __init__(self, seconds=3.0):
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
    streamer = Streamer(on_state=states.append, on_message=print)
    streamer.connect(ServerConfig(host=HOST, port=PORT, username="musicbot-test", certfile=str(cert), keyfile=str(key)))
    try:
        assert _wait(lambda: streamer.state is State.CONNECTED), states
        streamer.start_stream(SineCapture())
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
    streamer = Streamer(on_message=print)
    streamer.connect(ServerConfig(host=HOST, port=PORT, username="musicbot-hi", bitrate_kbps=10_000))
    try:
        assert _wait(lambda: streamer.state is State.CONNECTED)
        streamer.start_stream(SineCapture())
        assert _wait(lambda: len(received) > 50, timeout=10), f"got {len(received)} chunks"
    finally:
        streamer.disconnect()
        listener.stop()


@pytest.fixture
def listener():
    client = pymumble.Mumble(HOST, "listener-media", port=PORT, reconnect=False)
    client.set_receive_sound(True)
    received = []
    client.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, lambda user, chunk: received.append(chunk.pcm))
    client.start()
    client.is_ready()
    yield received
    client.stop()


@pytest.fixture
def media_dir(tmp_path):
    for name, seconds in (("a.flac", 1.5), ("b.flac", 1.5)):
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
             str(tmp_path / name)],
            check=True,
        )
    return tmp_path


def test_playlist_plays_file_then_url_and_finishes(listener, media_dir):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(media_dir))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/b.flac"

    streamer = Streamer(on_message=print)
    changes = []
    playlist = Playlist(streamer, on_change=lambda: changes.append(playlist.current))
    playlist.add(QueueItem(str(media_dir / "a.flac")))
    playlist.add(QueueItem(url))
    streamer.connect(ServerConfig(host=HOST, port=PORT, username="musicbot-media"))
    try:
        assert _wait(lambda: streamer.state is State.CONNECTED)
        started = time.time()
        playlist.play(0)
        assert _wait(lambda: 1 in changes, timeout=5), changes  # moved on to the URL
        assert _wait(lambda: not playlist.playing, timeout=6), changes  # and finished
        elapsed = time.time() - started
        # paced to real time: 3 s of audio must take about 3 s, not be dumped at once
        assert 2.5 < elapsed < 5, elapsed
        pcm = np.frombuffer(b"".join(listener), dtype=np.int16)
        assert len(pcm) / SAMPLE_RATE > 2.0, len(pcm) / SAMPLE_RATE
        assert streamer.state is State.CONNECTED
    finally:
        streamer.disconnect()
        server.shutdown()


def test_server_bot_obeys_chat_commands(tmp_path, media_dir):
    from pymumble_py3.constants import PYMUMBLE_CLBK_TEXTMESSAGERECEIVED

    from musicbot.commands import message_text
    from musicbot.server import Bot, BotOptions

    library = tmp_path / "music"
    library.mkdir()
    (media_dir / "a.flac").rename(library / "Test Tone.flac")
    bot = Bot(
        ServerConfig(host=HOST, port=PORT, username="musicbot-server"),
        BotOptions(data_dir=tmp_path / "data", library=library),
    )
    runner = threading.Thread(target=bot.run)
    runner.start()

    user = pymumble.Mumble(HOST, "dj", port=PORT, reconnect=False)
    user.set_receive_sound(True)
    replies, audio = [], []
    user.callbacks.set_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, lambda m: replies.append(message_text(m.message)))
    user.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, lambda u, c: audio.append(c.pcm))
    user.start()
    user.is_ready()
    try:
        assert _wait(lambda: bot.streamer.state is State.CONNECTED)
        user.my_channel().send_text_message("!play test tone")
        assert _wait(lambda: any(r.startswith("Playing Test Tone") for r in replies)), replies
        assert _wait(lambda: len(audio) > 30), len(audio)
        user.my_channel().send_text_message("!queue")
        assert _wait(lambda: any(r.startswith("Queue:") for r in replies)), replies
    finally:
        bot.stop()
        runner.join(timeout=10)
        user.stop()
    assert not runner.is_alive()
    saved = json.loads((tmp_path / "data" / "state.json").read_text())
    assert [e["title"] for e in saved["queue"]] == ["Test Tone"]
