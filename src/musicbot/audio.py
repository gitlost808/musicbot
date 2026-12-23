"""Local audio side: list PulseAudio/PipeWire sources and capture PCM from one."""

from __future__ import annotations

import json
import subprocess
import time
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


class Pacer:
    """Throttles a faster-than-real-time producer (ffmpeg decoding a file) to real time.

    Allows `lead_s` of audio to queue ahead; after a stall (slow network) it
    resynchronises instead of bursting to catch up.
    """

    def __init__(self, lead_s: float = 0.1, clock=time.monotonic, sleep=time.sleep):
        self.lead_s = lead_s
        self._clock, self._sleep = clock, sleep
        self._due: float | None = None

    def wait(self) -> None:
        now = self._clock()
        if self._due is None or now - self._due > 1.0:
            self._due = now
        ahead = self._due - now - self.lead_s
        if ahead > 0:
            self._sleep(ahead)
        self._due += FRAME_MS / 1000


class PcmProcess:
    """A subprocess writing mono 48 kHz s16le PCM to stdout, read one frame at a time."""

    needs_pacing = False  # True if the process produces audio faster than real time

    def __init__(self, label: str):
        self.label = label
        self._proc: subprocess.Popen[bytes] | None = None
        self._stopping = False

    def command(self) -> list[str]:
        raise NotImplementedError

    def start(self) -> None:
        self._proc = subprocess.Popen(
            self.command(), stdin=subprocess.DEVNULL,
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
        """The process's stderr if it exited abnormally (not after stop())."""
        if self._stopping or not self._proc:
            return None
        try:
            code = self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return None
        if code != 0 and self._proc.stderr:
            err = self._proc.stderr.read().decode(errors="replace").strip()
            return err.splitlines()[-1] if err else f"{self.command()[0]} exited with {code}"
        return None

    def stop(self) -> None:
        self._stopping = True
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()


class PulseCapture(PcmProcess):
    """Live capture from a PulseAudio/PipeWire source (mic, line-in or output monitor)."""

    def __init__(self, source_name: str, label: str | None = None):
        super().__init__(label or source_name)
        self.source_name = source_name

    def command(self) -> list[str]:
        return [
            "parec", f"--device={self.source_name}",
            "--format=s16le", f"--rate={SAMPLE_RATE}", "--channels=1",
            "--raw", f"--latency-msec={FRAME_MS}",
            "--client-name=musicbot", "--stream-name=Mumble stream",
        ]


class FfmpegInput(PcmProcess):
    """Decodes a file or a direct media/stream URL with ffmpeg."""

    needs_pacing = True

    def __init__(self, location: str, label: str | None = None, headers: dict[str, str] | None = None):
        super().__init__(label or location)
        self.location = location
        self.headers = headers or {}

    def command(self) -> list[str]:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
        if self.location.startswith(("http://", "https://")):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
            # A playlist from the web must not make ffmpeg read local files (file:, concat:, …)
            cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto"]
            if self.headers:
                cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in self.headers.items())]
        return cmd + [
            "-i", self.location, "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1",
        ]
