"""A persistent client certificate so the bot keeps one identity (and can be registered)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "musicbot"


def ensure_certificate(directory: Path | None = None) -> tuple[Path, Path]:
    """Return (certfile, keyfile), generating a self-signed pair on first use."""
    directory = directory or data_dir()
    cert, key = directory / "cert.pem", directory / "key.pem"
    if cert.exists() and key.exists():
        return cert, key
    directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "3650", "-subj", "/CN=musicbot",
            "-keyout", str(key), "-out", str(cert),
        ],
        check=True, capture_output=True,
    )
    key.chmod(0o600)
    return cert, key
