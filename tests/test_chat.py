import time

from test_playlist import FakeStreamer, resolver, wait_for

from musicbot.chat import ChatControl
from musicbot.media import QueueItem
from musicbot.playlist import Playlist
from musicbot.streamer import ChatMessage

ALICE = ChatMessage(sender="alice", session=1, registered=True, private=False, html="")
URL = "https://1.1.1.1/song.mp3"  # public IP literal: passes the private-URL guard without DNS


def make(may_autostart=lambda: True):
    s = FakeStreamer()
    s.on_chat = None
    p = Playlist(s, resolver=resolver)
    return s, p, ChatControl(s, p, may_autostart=may_autostart)


def test_play_queues_without_starting_while_host_is_busy():
    busy = True
    s, p, chat = make(may_autostart=lambda: busy)
    assert chat.handle("play", URL, ALICE) == f"Playing {URL}"
    s, p, chat = make(may_autostart=lambda: not busy)
    assert chat.handle("play", URL, ALICE) == f"Queued #1: {URL}"
    assert chat.handle("play", "", ALICE).startswith("PC audio is being streamed")
    time.sleep(0.05)
    assert s.started == []


def test_disabled_chat_ignores_messages():
    s, p, chat = make()
    replies = []
    s.reply = lambda to, html: replies.append(html)
    chat.enabled = False
    s.on_chat(ChatMessage("alice", 1, True, False, "!help"))
    time.sleep(0.1)
    assert replies == []
    chat.enabled = True
    s.on_chat(ChatMessage("alice", 1, True, False, "!help"))
    assert wait_for(lambda: replies and "commands" in replies[0])


def test_volume_from_chat_notifies_host():
    s, p, _ = make()
    s.gain = 1.0
    changed = []
    chat = ChatControl(s, p, on_settings=lambda: changed.append(s.gain))
    chat.handle("volume", "40", ALICE)
    assert changed == [0.4]
