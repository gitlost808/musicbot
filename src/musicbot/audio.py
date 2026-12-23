"""Local audio side: list PulseAudio/PipeWire sources and capture PCM from one."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Iterator

import numpy as np

SAMPLE_RATE = 48000  # Mumble's fixed sample rate
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * 2  # mono s16le

VIRTUAL_SINK_NAME = "musicbot"


@dataclass(frozen=True)
class Source:
    name: str
    description: str

    @property
    def is_monitor(self) -> bool:
        return self.name.endswith(".monitor")

    @property
    def label(self) -> str:
        return f"{self.description}  [{'output' if self.is_monitor else 'input'}]"


def parse_sources(pactl_json: str) -> list[Source]:
    """Parse `pactl -f json list sources`; monitors (playback capture) first."""
    sources = [
        Source(name=s["name"], description=s.get("description") or s["name"])
        for s in json.loads(pactl_json)
    ]
    return sorted(sources, key=lambda s: (not s.is_monitor, s.description.lower()))


def list_sources() -> list[Source]:
    out = subprocess.run(
        ["pactl", "-f", "json", "list", "sources"],
        check=True, capture_output=True, text=True,
    ).stdout
    return parse_sources(out)


def virtual_sink_exists() -> bool:
    out = subprocess.run(
        ["pactl", "list", "short", "sinks"], check=True, capture_output=True, text=True
    ).stdout
    return any(line.split("\t")[1:2] == [VIRTUAL_SINK_NAME] for line in out.splitlines())


def create_virtual_sink() -> str:
    """Create a null sink apps can play into; returns its monitor source name.

    Lives until PipeWire restarts. Idempotent.
    """
    if not virtual_sink_exists():
        subprocess.run(
            [
                "pactl", "load-module", "module-null-sink",
                f"sink_name={VIRTUAL_SINK_NAME}",
                "sink_properties=device.description=Musicbot",
            ],
            check=True, capture_output=True, text=True,
        )
    return f"{VIRTUAL_SINK_NAME}.monitor"


def apply_gain(frame: bytes, gain: float) -> tuple[bytes, float]:
    """Scale an s16le frame; return (scaled frame, peak in 0..1 after scaling)."""
    samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
    if gain != 1.0:
        samples *= gain
    np.clip(samples, -32768, 32767, out=samples)
    peak = float(np.max(np.abs(samples))) / 32768 if samples.size else 0.0
    return samples.astype(np.int16).tobytes(), peak


class SilenceGate:
    """Stop transmitting during silence so the bot isn't shown as always talking.

    Keeps sending for `hangover_frames` after the last audible frame so quiet
    passages and song gaps don't get chopped.
    """

    def __init__(self, threshold: float = 1e-3, hangover_frames: int = 50):
        self.threshold = threshold
        self.hangover_frames = hangover_frames
        self._remaining = 0

    def should_send(self, peak: float) -> bool:
        if peak > self.threshold:
            self._remaining = self.hangover_frames
            return True
        if self._remaining > 0:
            self._remaining -= 1
            return True
        return False


class Capture:
    """Reads mono 48 kHz s16le PCM from a source via `parec`, one frame at a time."""

    def __init__(self, source_name: str):
        self.source_name = source_name
        self._proc: subprocess.Popen[bytes] | None = None
        self._stopping = False

    def start(self) -> None:
        self._proc = subprocess.Popen(
            [
                "parec", f"--device={self.source_name}",
                "--format=s16le", f"--rate={SAMPLE_RATE}", "--channels=1",
                "--raw", f"--latency-msec={FRAME_MS}",
                "--client-name=musicbot", "--stream-name=Mumble stream",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def frames(self) -> Iterator[bytes]:
        assert self._proc and self._proc.stdout
        while True:
            frame = self._proc.stdout.read(FRAME_BYTES)
            if len(frame) < FRAME_BYTES:
                return
            yield frame

    def error(self) -> str | None:
        """parec's stderr if it exited abnormally."""
        if self._stopping:
            return None
        if self._proc and self._proc.poll() not in (None, 0) and self._proc.stderr:
            return self._proc.stderr.read().decode(errors="replace").strip() or "parec failed"
        return None

    def stop(self) -> None:
        if self._stopping:
            return None
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()
