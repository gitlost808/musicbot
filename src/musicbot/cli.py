"""Headless entry point: `musicbot-cli HOST --source NAME`."""

from __future__ import annotations

import argparse
import getpass
import signal
import threading

from musicbot.audio import list_sources
from musicbot.certs import ensure_certificate
from musicbot.streamer import DEFAULT_BITRATE_KBPS, ServerConfig, State, Streamer


def main() -> None:
    p = argparse.ArgumentParser(description="Stream a local audio source to a Mumble server")
    p.add_argument("host", nargs="?")
    p.add_argument("--port", type=int, default=64738)
    p.add_argument("--user", default="musicbot")
    p.add_argument("--channel", default="")
    p.add_argument("--source", help="PulseAudio/PipeWire source name (see --list)")
    p.add_argument("--password", action="store_true", help="prompt for the server password")
    p.add_argument("--volume", type=float, default=1.0)
    p.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE_KBPS, help="kbit/s")
    p.add_argument("--list", action="store_true", help="list sources and exit")
    args = p.parse_args()

    if args.list or not args.host:
        for s in list_sources():
            print(f"{s.name}\t{s.label}")
        return
    if not args.source:
        p.error("--source is required (see --list)")

    cert, key = ensure_certificate()
    cfg = ServerConfig(
        host=args.host, port=args.port, username=args.user, channel=args.channel,
        password=getpass.getpass("Server password: ") if args.password else "",
        certfile=str(cert), keyfile=str(key), bitrate_kbps=args.bitrate,
    )
    done = threading.Event()
    started = threading.Event()

    def on_state(state: State) -> None:
        if state is State.CONNECTED and not started.is_set():
            started.set()
            streamer.start_stream(args.source)
        elif state is State.DISCONNECTED:
            done.set()

    streamer = Streamer(on_state=on_state, on_message=print)
    streamer.gain = args.volume
    signal.signal(signal.SIGINT, lambda *_: streamer.disconnect())
    signal.signal(signal.SIGTERM, lambda *_: streamer.disconnect())
    streamer.connect(cfg)
    while not done.wait(0.5):
        pass


if __name__ == "__main__":
    main()
