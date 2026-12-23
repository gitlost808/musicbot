import os
import shutil
import subprocess
import time

import numpy as np
import pytest

from musicbot.appcapture import AppCapture, downmix, list_apps, plan_links


def node(id, **props):
    return {"id": id, "type": "PipeWire:Interface:Node", "info": {"props": props}}


def port(id, node_id, direction, channel):
    return {"id": id, "type": "PipeWire:Interface:Port",
            "info": {"direction": direction, "props": {"node.id": node_id, "audio.channel": channel}}}


def link(out, inp):
    return {"id": 900 + out, "type": "PipeWire:Interface:Link",
            "info": {"output-port-id": out, "input-port-id": inp}}


PLAYBACK = "Stream/Output/Audio"
GRAPH = [
    node(1, **{"node.name": "rec", "media.class": "Stream/Input/Audio"}),
    port(10, 1, "input", "FL"), port(11, 1, "input", "FR"),
    node(2, **{"application.name": "Firefox", "media.class": PLAYBACK}),  # stereo tab
    port(20, 2, "output", "FL"), port(21, 2, "output", "FR"),
    node(3, **{"application.name": "Firefox", "media.class": PLAYBACK}),  # mono tab
    port(30, 3, "output", "MONO"),
    node(4, **{"application.name": "Spotify", "media.class": PLAYBACK}),
    port(40, 4, "output", "FL"),
    node(5, **{"node.name": "speakers", "media.class": "Audio/Sink"}),
    link(20, 10),  # already linked
]


def test_plan_links_covers_all_streams_of_the_app_only():
    assert sorted(plan_links(GRAPH, "rec", "Firefox")) == [(21, 11), (30, 10), (30, 11)]


def test_plan_links_without_recorder_or_app():
    assert plan_links(GRAPH, "missing", "Firefox") == []
    assert plan_links(GRAPH, "rec", "Nobody") == []


def test_list_apps_groups_streams():
    assert [(a.name, a.streams) for a in list_apps(GRAPH)] == [("Firefox", 2), ("Spotify", 1)]
    assert list_apps(GRAPH)[0].label == "Firefox  [app, 2 streams]"


def test_downmix_averages_without_clipping():
    stereo = np.array([32767, 32767, -32768, -32768, 1000, -1000], dtype=np.int16).tobytes()
    assert np.frombuffer(downmix(stereo), dtype=np.int16).tolist() == [32767, -32768, 0]


needs_pipewire = pytest.mark.skipif(
    not (shutil.which("pw-dump") and shutil.which("pw-play") and shutil.which("ffmpeg")),
    reason="needs a running PipeWire with pw-dump/pw-play",
)


@needs_pipewire
def test_captures_streams_of_one_app_including_late_ones(tmp_path):
    """Real PipeWire. The test player isn't connected to any device, so nothing is audible."""
    tone = tmp_path / "tone.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                    "-ac", "2", str(tone)], check=True)
    app = f"musicbot-test-{os.getpid()}"

    def play():
        return subprocess.Popen(["pw-play", "-P", f'{{ "node.autoconnect": false, "application.name": "{app}" }}',
                                 str(tone)], stderr=subprocess.DEVNULL)

    players = [play()]
    capture = AppCapture(app)
    try:
        time.sleep(0.3)
        capture.start()
        frames = capture.frames()
        peaks = [np.abs(np.frombuffer(next(frames), dtype=np.int16)).max() for _ in range(75)]
        assert max(peaks[25:]) > 1000, "first stream not captured"  # tone is ~-18 dBFS
        players.append(play())  # like a new browser tab starting to play
        time.sleep(1.5)
        graph_links = subprocess.run(["pw-link", "-l"], capture_output=True, text=True).stdout
        assert graph_links.count(capture.node_name) >= 4, graph_links  # 2 streams x 2 channels
        assert capture.link_error is None
    finally:
        capture.stop()
        for p in players:
            p.terminate()
            p.wait()
