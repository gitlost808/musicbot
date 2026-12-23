"""Headless entry point: `musicbot-cli HOST --source NAME` or `--play FILE_OR_URL...`."""

from __future__ import annotations

import argparse
import functools
import getpass
import signal
import threading

from musicbot.appcapture import APP_PREFIX, AppCapture, list_apps
from musicbot.audio import PulseCapture, list_sources
from musicbot.certs import ensure_certificate
from musicbot.media import QueueItem, resolve
from musicbot.playlist import Playlist
from musicbot.streamer import DEFAULT_BITRATE_KBPS, ServerConfig, State, Streamer


def main() -> None:
    p = argparse.ArgumentParser(description="Stream audio to a Mumble server")
    p.add_argument("host", nargs="?")
    p.add_argument("--port", type=int, default=64738)
    p.add_argument("--user", default="musicbot")
    p.add_argument("--channel", default="")
    what = p.add_mutually_exclusive_group()
    what.add_argument("--source", help="source name or app:NAME for one application (see --list)")
    what.add_argument("--play", nargs="+", metavar="FILE_OR_URL",
                      help="files, stream URLs or page URLs (via yt-dlp), played in order")
    p.add_argument("--repeat", action="store_true", help="loop the --play list")
    p.add_argument("--cookies-from-browser", metavar="BROWSER",
                   help="let yt-dlp use this browser's cookies (e.g. firefox) for page URLs")
    p.add_argument("--password", action="store_true", help="prompt for the server password")
    p.add_argument("--volume", type=float, default=1.0)
    p.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE_KBPS, help="kbit/s")
    p.add_argument("--list", action="store_true", help="list sources and exit")
    args = p.parse_args()

    if args.list or not args.host:
        for app in list_apps():
            print(f"{app.source_name}\t{app.label}")
        for s in list_sources():
            print(f"{s.name}\t{s.label}")
        return
    if not (args.source or args.play):
        p.error("give --source (see --list) or --play")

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
            if args.source:
                streamer.start_stream(
                    AppCapture(args.source[len(APP_PREFIX):]) if args.source.startswith(APP_PREFIX)
                    else PulseCapture(args.source)
                )
            else:
                playlist.play(0)
        elif state is State.DISCONNECTED:
            done.set()

    def on_playlist_change() -> None:
        if started.is_set() and not playlist.playing:  # queue finished or stopped
            streamer.disconnect()

    streamer = Streamer(on_state=on_state, on_message=print)
    streamer.gain = args.volume
    playlist = Playlist(streamer, on_change=on_playlist_change)
    playlist.repeat = args.repeat
    if args.cookies_from_browser:
        playlist.resolver = functools.partial(resolve, cookies_from_browser=args.cookies_from_browser)
    for location in args.play or []:
        playlist.add(QueueItem(location))
    signal.signal(signal.SIGINT, lambda *_: streamer.disconnect())
    signal.signal(signal.SIGTERM, lambda *_: streamer.disconnect())
    streamer.connect(cfg)
    while not done.wait(0.5):
        pass


if __name__ == "__main__":
    main()
