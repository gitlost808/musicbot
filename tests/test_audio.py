import json

import numpy as np

from musicbot.audio import FRAME_BYTES, SilenceGate, apply_gain, parse_sources
from musicbot.certs import ensure_certificate


def test_parse_sources_puts_monitors_first():
    raw = json.dumps([
        {"name": "alsa_input.mic", "description": "Mic"},
        {"name": "alsa_output.speakers.monitor", "description": "Monitor of Speakers"},
    ])
    sources = parse_sources(raw)
    assert [s.name for s in sources] == ["alsa_output.speakers.monitor", "alsa_input.mic"]
    assert sources[0].is_monitor and not sources[1].is_monitor
    assert sources[0].label.endswith("[output]")


def _frame(value: int) -> bytes:
    return np.full(FRAME_BYTES // 2, value, dtype=np.int16).tobytes()


def test_apply_gain_scales_and_reports_peak():
    out, peak = apply_gain(_frame(1000), 2.0)
    assert np.frombuffer(out, dtype=np.int16)[0] == 2000
    assert abs(peak - 2000 / 32768) < 1e-6


def test_apply_gain_clips_instead_of_wrapping():
    out, peak = apply_gain(_frame(30000), 2.0)
    assert np.frombuffer(out, dtype=np.int16)[0] == 32767
    out, _ = apply_gain(_frame(-30000), 2.0)
    assert np.frombuffer(out, dtype=np.int16)[0] == -32768


def test_silence_gate_holds_open_then_closes():
    gate = SilenceGate(threshold=0.01, hangover_frames=2)
    assert not gate.should_send(0.0)
    assert gate.should_send(0.5)
    assert gate.should_send(0.0)
    assert gate.should_send(0.0)
    assert not gate.should_send(0.0)


def test_certificate_is_created_once(tmp_path):
    cert, key = ensure_certificate(tmp_path)
    assert b"BEGIN CERTIFICATE" in cert.read_bytes()
    assert key.stat().st_mode & 0o777 == 0o600
    first = cert.read_bytes()
    assert ensure_certificate(tmp_path)[0].read_bytes() == first


def test_bandwidth_stays_below_server_limit():
    from musicbot.streamer import choose_bandwidth

    assert choose_bandwidth(128, 558_000) == 128_000
    assert choose_bandwidth(256, 72_000) == int(72_000 * 0.7)
    assert choose_bandwidth(96, None) == 96_000
