"""Chat command parsing, music library search and URL safety for the server bot."""

from __future__ import annotations

import html
import ipaddress
import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

AUDIO_SUFFIXES = {
    ".mp3", ".flac", ".ogg", ".opus", ".oga", ".wav", ".m4a", ".aac", ".wma",
    ".mka", ".webm", ".mp4", ".mkv", ".alac", ".aiff", ".ape", ".wv",
}

_LINK = re.compile(r"""<a\b[^>]*\bhref=(["'])(.*?)\1[^>]*>.*?</a>""", re.IGNORECASE | re.DOTALL)
_BREAK = re.compile(r"<br\s*/?>|</p>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")


def message_text(message_html: str) -> str:
    """Plain text of a Mumble chat message; links become their target URL."""
    text = _LINK.sub(lambda m: f" {m.group(2)} ", message_html)
    text = _BREAK.sub(" ", text)
    text = _TAG.sub("", text)
    return " ".join(html.unescape(text).split())


def parse_command(message_html: str, prefix: str = "!") -> tuple[str, str] | None:
    """`!play foo bar` -> ("play", "foo bar"); None if it isn't a command."""
    text = message_text(message_html)
    if not text.startswith(prefix) or len(text) == len(prefix):
        return None
    name, _, arg = text[len(prefix):].partition(" ")
    return name.lower(), arg.strip()


class Library:
    """Audio files under a directory, searchable by words in their path."""

    def __init__(self, root: Path | None):
        self.root = root.resolve() if root else None

    def files(self) -> list[Path]:
        if not self.root or not self.root.is_dir():
            return []
        found = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if Path(name).suffix.lower() in AUDIO_SUFFIXES:
                    found.append(Path(dirpath, name))
        return found

    def search(self, query: str) -> list[Path]:
        words = query.lower().split()
        if not words:
            return []
        return [f for f in self.files() if all(w in self.relative(f).lower() for w in words)]

    def relative(self, path: Path) -> str:
        assert self.root
        return str(path.relative_to(self.root))


class UnsafeUrlError(Exception):
    pass


def check_public_url(url: str) -> None:
    """Refuse URLs that point at the bot's own host or private networks.

    Chat users could otherwise make the server fetch internal services (SSRF).
    """
    host = urlparse(url).hostname
    if not host:
        raise UnsafeUrlError("URL has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise UnsafeUrlError(f"can't resolve {host}") from e
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])
        if not address.is_global:
            raise UnsafeUrlError(f"{host} is a local/private address")
