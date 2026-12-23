import http.server
import subprocess
import threading

import pytest

from musicbot.audio import FRAME_BYTES, FfmpegInput, Pacer
from musicbot.media import (
    QueueItem, ResolveError, has_media_suffix, is_media_content_type, probe_is_media, resolve,
)


@pytest.mark.parametrize("url, direct", [
    ("https://example.org/song.mp3", True),
    ("https://example.org/hls/playlist.m3u8?token=1", True),
    ("https://ice1.example.org/groovesalad-128-mp3", False),  # needs a probe
    ("https://www.youtube.com/watch?v=abc", False),
])
def test_has_media_suffix(url, direct):
    assert has_media_suffix(url) is direct


@pytest.mark.parametrize("ctype, media", [
    ("audio/mpeg", True), ("audio/aacp", True), ("application/ogg", True),
    ("application/vnd.apple.mpegurl", True), ("audio/x-scpls", True),
    ("text/html; charset=utf-8", False), ("application/json", False),
])
def test_is_media_content_type(ctype, media):
    assert is_media_content_type(ctype) is media


@pytest.fixture
def http_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            if self.path == "/radio":
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("icy-br", "128")
            elif self.path == "/page":
                self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"x" * 10)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_probe_tells_streams_from_pages(http_server):
    assert probe_is_media(f"{http_server}/radio") is True
    assert probe_is_media(f"{http_server}/page") is False
    assert probe_is_media("http://127.0.0.1:1/") is None  # unreachable


def test_resolve_plays_probed_stream_directly(http_server):
    audio = resolve(QueueItem(f"{http_server}/radio"))
    assert audio.location == f"{http_server}/radio"


def test_queue_item_titles():
    assert QueueItem("/music/a song.flac").title == "a song.flac"
    assert QueueItem("https://x.org/s.mp3").title == "https://x.org/s.mp3"


def test_resolve_missing_file():
    with pytest.raises(ResolveError):
        resolve(QueueItem("/nonexistent/file.flac"))


def test_ffmpeg_decodes_file_to_48k_mono(tmp_path):
    path = tmp_path / "tone.flac"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=1:sample_rate=44100", "-ac", "2", str(path)], check=True)
    audio = resolve(QueueItem(str(path)))
    assert isinstance(audio, FfmpegInput) and audio.needs_pacing
    audio.start()
    frames = list(audio.frames())
    assert all(len(f) == FRAME_BYTES for f in frames)
    assert 48 <= len(frames) <= 50  # 1 s = 50 frames of 20 ms (last partial frame dropped)
    assert audio.error() is None


def test_ffmpeg_reports_unreadable_file(tmp_path):
    path = tmp_path / "junk.mp3"
    path.write_bytes(b"not audio at all" * 100)
    audio = FfmpegInput(str(path))
    audio.start()
    assert list(audio.frames()) == []
    assert audio.error()


def test_url_headers_are_passed_to_ffmpeg():
    cmd = FfmpegInput("https://cdn.example.org/x", headers={"User-Agent": "UA"}).command()
    assert cmd[cmd.index("-headers") + 1] == "User-Agent: UA\r\n"
    assert "-reconnect" in cmd


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def test_pacer_lets_a_lead_build_then_throttles():
    c = FakeClock()
    pacer = Pacer(lead_s=0.1, clock=c.clock, sleep=c.sleep)
    for _ in range(6):  # the first 0.1 s (+ the current frame) goes straight through
        pacer.wait()
    assert c.slept == []
    for _ in range(50):
        pacer.wait()
    # 56 frames = 1.12 s of audio, released by t = 1.0 s: real time with a 0.1 s lead
    assert abs((c.now - 100.0) - 1.0) < 1e-6


def test_pacer_resyncs_after_a_stall():
    c = FakeClock()
    pacer = Pacer(lead_s=0.1, clock=c.clock, sleep=c.sleep)
    pacer.wait()
    c.now += 5  # network stall
    for _ in range(10):
        pacer.wait()
    assert sum(c.slept) < 0.2  # no catch-up burst, no long sleep either


def test_ytdlp_errors_are_shortened():
    from musicbot.media import _short_ytdlp_error

    yt = ("ERROR: [youtube] abc: Sign in to confirm you\u2019re not a bot. This helps protect our "
          "community. Use --cookies-from-browser or --cookies for the authentication.")
    assert _short_ytdlp_error(yt) == "[youtube] abc: Sign in to confirm you\u2019re not a bot. This helps protect our community"
    long = "ERROR: [generic] x: Unable to download webpage: boom (caused by TransportError('...'))"
    assert _short_ytdlp_error(long) == "[generic] x: Unable to download webpage: boom"


class FakeYtdlp:
    """Records yt-dlp calls and answers like it would."""

    def __init__(self, monkeypatch, fail_with_cookies=None):
        self.calls = []
        self.fail_with_cookies = fail_with_cookies

        def run(cmd, **kw):
            self.calls.append(cmd)
            if "--cookies-from-browser" in cmd and self.fail_with_cookies:
                raise subprocess.CalledProcessError(1, cmd, "", self.fail_with_cookies)
            out = '{"url": "https://cdn.example.org/a.webm", "title": "Song", "http_headers": {}}'
            return subprocess.CompletedProcess(cmd, 0, out, "")

        import musicbot.media as media
        monkeypatch.setattr(media.subprocess, "run", run)
        monkeypatch.setattr(media, "probe_is_media", lambda url: False)
        monkeypatch.setattr(media.shutil, "which", lambda name: "/usr/bin/" + name)


PAGE = "https://www.youtube.com/watch?v=abc"


def test_cookies_are_passed_to_ytdlp(monkeypatch):
    fake = FakeYtdlp(monkeypatch)
    item = QueueItem(PAGE)
    audio = resolve(item, cookies_from_browser="firefox")
    assert fake.calls[0][fake.calls[0].index("--cookies-from-browser") + 1] == "firefox"
    assert audio.location == "https://cdn.example.org/a.webm" and item.title == "Song"


def test_unreadable_cookies_fall_back_to_none(monkeypatch):
    fake = FakeYtdlp(monkeypatch, fail_with_cookies="ERROR: could not find firefox cookies database in '/x'")
    assert resolve(QueueItem(PAGE), cookies_from_browser="firefox").location.startswith("https://cdn")
    assert len(fake.calls) == 2 and "--cookies-from-browser" not in fake.calls[1]


def test_site_errors_with_cookies_are_not_retried(monkeypatch):
    fake = FakeYtdlp(monkeypatch, fail_with_cookies=(
        "ERROR: [youtube] abc: Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies"))
    with pytest.raises(ResolveError, match="Sign in"):
        resolve(QueueItem(PAGE), cookies_from_browser="firefox")
    assert len(fake.calls) == 1


def test_no_cookies_by_default(monkeypatch):
    fake = FakeYtdlp(monkeypatch)
    resolve(QueueItem(PAGE))
    assert "--cookies-from-browser" not in fake.calls[0]
