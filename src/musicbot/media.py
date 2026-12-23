"""Files and stream URLs: turn what the user added into something ffmpeg can play."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from musicbot.audio import FfmpegInput

# A URL whose path ends like this is a media file or playlist ffmpeg reads directly,
# so there's no need to ask the server first.
DIRECT_SUFFIXES = (
    ".mp3", ".ogg", ".opus", ".oga", ".flac", ".wav", ".aac", ".m4a", ".mp4", ".webm",
    ".mkv", ".m3u", ".m3u8", ".pls", ".xspf",
)
RESOLVE_TIMEOUT_S = 60  # YouTube lookups can take ~15 s
# Browsers yt-dlp can read cookies from (lets it use your logins, e.g. YouTube's
# "confirm you're not a bot" check). Cookies are read locally, never copied elsewhere.
COOKIE_BROWSERS = ("firefox", "chromium", "chrome", "brave", "edge", "opera", "vivaldi")

log = logging.getLogger("musicbot")
PROBE_TIMEOUT_S = 10


def is_url(location: str) -> bool:
    return urlparse(location).scheme in ("http", "https")


def has_media_suffix(url: str) -> bool:
    return urlparse(url).path.lower().endswith(DIRECT_SUFFIXES)


def is_media_content_type(content_type: str) -> bool:
    """True for audio/video streams and playlists, False for web pages and the like."""
    ctype = content_type.split(";")[0].strip().lower()
    return (
        ctype.startswith(("audio/", "video/"))
        or ctype in ("application/ogg", "application/vnd.apple.mpegurl",
                     "application/x-mpegurl", "application/octet-stream")
    )


def probe_is_media(url: str, timeout: float = PROBE_TIMEOUT_S) -> bool | None:
    """Ask the server what `url` is. None if it can't be reached or doesn't say."""
    request = Request(url, headers={"User-Agent": "musicbot", "Icy-MetaData": "0"})
    try:
        with urlopen(request, timeout=timeout) as response:  # headers only; body is never read
            if response.headers.get("icy-name") or response.headers.get("icy-br"):
                return True  # Shoutcast/Icecast
            ctype = response.headers.get_content_type() if response.headers.get("Content-Type") else ""
    except (OSError, ValueError):
        return None
    return is_media_content_type(ctype) if ctype else None


@dataclass
class QueueItem:
    location: str  # file path or URL
    title: str = ""

    def __post_init__(self) -> None:
        if not self.title:
            self.title = self.location if is_url(self.location) else Path(self.location).name


class ResolveError(Exception):
    pass


def _short_ytdlp_error(stderr: str) -> str:
    lines = stderr.strip().splitlines()
    msg = lines[-1].removeprefix("ERROR: ") if lines else "yt-dlp failed"
    msg = msg.split(" (caused by ")[0].split(". Use --cookies")[0]
    return msg if len(msg) <= 160 else msg[:157] + "…"


def _is_cookie_loading_error(stderr: str) -> bool:
    """yt-dlp failed reading the browser's cookies (not the site rejecting us)."""
    msg = _short_ytdlp_error(stderr)
    return not msg.startswith("[") and "cookie" in stderr.lower()


def _ytdlp(url: str, cookies_from_browser: str | None) -> dict:
    cmd = ["yt-dlp", "--dump-json", "--no-playlist", "--no-warnings", "-f", "bestaudio/best"]
    if cookies_from_browser:
        cmd += ["--cookies-from-browser", cookies_from_browser]
    out = subprocess.run(
        cmd + [url], check=True, capture_output=True, text=True, timeout=RESOLVE_TIMEOUT_S,
    ).stdout
    return json.loads(out)


def resolve(item: QueueItem, cookies_from_browser: str | None = None) -> FfmpegInput:
    """Build the ffmpeg input for an item; page URLs go through yt-dlp. Blocking.

    With `cookies_from_browser` (e.g. "firefox") yt-dlp uses that browser's cookies,
    falling back to none if they can't be read.
    """
    if not is_url(item.location):
        if not Path(item.location).is_file():
            raise ResolveError(f"File not found: {item.location}")
        return FfmpegInput(item.location, label=item.title)
    if (
        has_media_suffix(item.location)
        or not shutil.which("yt-dlp")
        or probe_is_media(item.location)  # radio streams, direct links without a suffix
    ):
        return FfmpegInput(item.location, label=item.title)
    # A web page (or the server wouldn't say): let yt-dlp find the audio in it.
    try:
        try:
            info = _ytdlp(item.location, cookies_from_browser)
        except subprocess.CalledProcessError as e:
            if not (cookies_from_browser and _is_cookie_loading_error(e.stderr)):
                raise
            log.warning("Can't use %s cookies (%s); trying without", cookies_from_browser,
                        _short_ytdlp_error(e.stderr))
            info = _ytdlp(item.location, None)
    except subprocess.CalledProcessError as e:
        if "Unsupported URL" in e.stderr:  # not a site yt-dlp knows: let ffmpeg try it
            return FfmpegInput(item.location, label=item.title)
        raise ResolveError(_short_ytdlp_error(e.stderr)) from e
    except subprocess.TimeoutExpired as e:
        raise ResolveError("yt-dlp timed out") from e
    if item.title == item.location and info.get("title"):
        item.title = info["title"]
    return FfmpegInput(info["url"], label=item.title, headers=info.get("http_headers"))
