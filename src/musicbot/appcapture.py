"""Capture one application's playback (e.g. Firefox) via PipeWire, without rerouting it.

A `pw-record` stream that doesn't connect anywhere by itself is linked
to every output stream of the chosen app with `pw-link`. The app keeps playing
to your speakers as before; PipeWire also mixes it into the recorder. Apps open
and close streams all the time (Firefox: one per tab/player), so a watcher links
new ones as they appear.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from dataclasses import dataclass
from typing import Iterator

import numpy as np

from musicbot.audio import FRAME_BYTES, FRAME_MS, SAMPLE_RATE, PcmProcess

APP_PREFIX = "app:"  # source names for apps look like "app:Firefox"
WATCH_INTERVAL_S = 1.0
# Which recorder channel(s) each app channel feeds. Anything else (surround) is left out.
CHANNEL_MAP = {"FL": ("FL",), "FR": ("FR",), "MONO": ("FL", "FR")}


@dataclass(frozen=True)
class App:
    name: str
    streams: int

    @property
    def source_name(self) -> str:
        return APP_PREFIX + self.name

    @property
    def label(self) -> str:
        n = self.streams
        return f"{self.name}  [app, {n} stream{'s' if n != 1 else ''}]"


def pw_dump() -> list[dict]:
    out = subprocess.run(["pw-dump"], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def _app_name(props: dict) -> str:
    return props.get("application.name") or props.get("node.name") or "?"


def _playback_nodes(graph: list[dict]) -> dict[int, dict]:
    return {
        o["id"]: o["info"]["props"]
        for o in graph
        if o.get("type") == "PipeWire:Interface:Node"
        and o.get("info", {}).get("props", {}).get("media.class") == "Stream/Output/Audio"
    }


def list_apps(graph: list[dict] | None = None) -> list[App]:
    """Apps that currently have playback streams, by name."""
    counts: dict[str, int] = {}
    for props in _playback_nodes(graph if graph is not None else pw_dump()).values():
        name = _app_name(props)
        counts[name] = counts.get(name, 0) + 1
    return [App(n, c) for n, c in sorted(counts.items(), key=lambda kv: kv[0].lower())]


def plan_links(graph: list[dict], recorder_node_name: str, app_name: str) -> list[tuple[int, int]]:
    """(output port, input port) pairs still needed to feed the app into the recorder."""
    nodes = {o["id"]: o["info"]["props"] for o in graph if o.get("type") == "PipeWire:Interface:Node"}
    recorder = next((i for i, p in nodes.items() if p.get("node.name") == recorder_node_name), None)
    if recorder is None:
        return []
    app_nodes = {i for i, p in _playback_nodes(graph).items() if _app_name(p) == app_name}
    inputs: dict[str, int] = {}
    outputs: list[tuple[int, str]] = []
    for o in graph:
        if o.get("type") != "PipeWire:Interface:Port":
            continue
        info = o.get("info", {})
        props = info.get("props", {})
        node = props.get("node.id")
        if node == recorder and info.get("direction") == "input":
            inputs[props.get("audio.channel", "")] = o["id"]
        elif node in app_nodes and info.get("direction") == "output":
            outputs.append((o["id"], props.get("audio.channel", "")))
    existing = {
        (o["info"]["output-port-id"], o["info"]["input-port-id"])
        for o in graph
        if o.get("type") == "PipeWire:Interface:Link" and "info" in o
    }
    wanted = [
        (out_port, inputs[ch])
        for out_port, channel in outputs
        for ch in CHANNEL_MAP.get(channel, ())
        if ch in inputs
    ]
    return [pair for pair in wanted if pair not in existing]


def downmix(stereo: bytes) -> bytes:
    """Interleaved s16 stereo -> s16 mono (average, so it can't clip)."""
    samples = np.frombuffer(stereo, dtype=np.int16).reshape(-1, 2).astype(np.int32)
    return (samples.sum(axis=1) // 2).astype(np.int16).tobytes()


class AppCapture(PcmProcess):
    """Live capture of everything one application plays."""

    def __init__(self, app_name: str):
        super().__init__(app_name)
        self.app_name = app_name
        self.node_name = f"musicbot-capture-{os.getpid()}-{id(self):x}"
        self._watch_stop = threading.Event()
        self._watcher: threading.Thread | None = None
        self.link_error: str | None = None

    def command(self) -> list[str]:
        props = {
            "node.name": self.node_name,
            "node.description": f"Musicbot: {self.app_name}",
            "media.name": f"Mumble stream of {self.app_name}",
            "node.autoconnect": False,  # we pick what it hears, not the session manager
        }
        return [
            "pw-record", "--raw", "--format", "s16", f"--rate={SAMPLE_RATE}", "--channels=2",
            f"--latency={FRAME_MS}ms", "-P", json.dumps(props), "-",
        ]

    def start(self) -> None:
        super().start()
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()

    def frames(self) -> Iterator[bytes]:
        assert self._proc and self._proc.stdout
        while True:
            chunk = self._proc.stdout.read(FRAME_BYTES * 2)
            if len(chunk) < FRAME_BYTES * 2:
                return
            yield downmix(chunk)

    def stop(self) -> None:
        self._watch_stop.set()
        super().stop()  # links go away with the recorder node

    def _watch(self) -> None:
        while not self._watch_stop.is_set():
            try:
                for out_port, in_port in plan_links(pw_dump(), self.node_name, self.app_name):
                    result = subprocess.run(
                        ["pw-link", str(out_port), str(in_port)], capture_output=True, text=True,
                    )
                    # "File exists": raced with an earlier pass; "No such": stream just closed
                    if result.returncode and not any(
                        s in result.stderr for s in ("File exists", "No such", "not found")
                    ):
                        self.link_error = result.stderr.strip() or "pw-link failed"
            except (OSError, subprocess.CalledProcessError, ValueError) as e:
                self.link_error = str(e)
            self._watch_stop.wait(WATCH_INTERVAL_S)
