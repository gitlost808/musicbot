import json

import pytest

from musicbot.server import Bot, BotOptions
from musicbot.streamer import ChatMessage, ServerConfig


def chat(sender="alice", registered=True):
    return ChatMessage(sender=sender, session=1, registered=registered, private=False, html="")


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "music"
    (lib / "Queen").mkdir(parents=True)
    for name in ("Bohemian Rhapsody.flac", "Radio Ga Ga.flac"):
        (lib / "Queen" / name).touch()
    return lib


def make_bot(tmp_path, library=None, **kw):
    opts = BotOptions(data_dir=tmp_path / "data", library=library, **kw)
    return Bot(ServerConfig(host="unused"), opts)


def test_play_from_library_and_queue_listing(tmp_path, library):
    bot = make_bot(tmp_path, library)
    reply = bot.chat.handle("play", "queen", chat())
    assert reply.startswith("Playing Queen/Bohemian Rhapsody") and "1 more matches" in reply
    # not connected in this test, so playback stops again; the next play queues/starts
    assert bot.chat.handle("play", "ga ga", chat()).endswith("Queen/Radio Ga Ga")
    listing = bot.chat.handle("queue", "", chat())
    assert "1. Queen/Bohemian Rhapsody" in listing and "2. Queen/Radio Ga Ga" in listing


def test_play_refuses_private_urls_unless_allowed(tmp_path):
    bot = make_bot(tmp_path)
    assert bot.chat.handle("play", "http://127.0.0.1:8200/", chat()).startswith("Refused")
    assert bot.playlist.items == []
    bot = make_bot(tmp_path, allow_private_urls=True)
    assert "127.0.0.1" in bot.chat.handle("play", "http://127.0.0.1:8200/", chat())
    assert len(bot.playlist.items) == 1


def test_non_url_without_library(tmp_path):
    assert "no music library" in make_bot(tmp_path).chat.handle("play", "something", chat())


def test_admins_gate_control_but_not_reading(tmp_path, library):
    bot = make_bot(tmp_path, library, admins={"alice"})
    assert bot.chat.handle("play", "queen", chat("mallory")).startswith("Sorry")
    assert bot.chat.handle("play", "queen", chat("alice", registered=False)).startswith("Sorry")  # spoofed name
    assert bot.chat.handle("play", "queen", chat("alice")).startswith("Playing")
    assert bot.chat.handle("queue", "", chat("mallory")).startswith("Queue")


def test_volume_repeat_remove_and_unknown(tmp_path, library):
    bot = make_bot(tmp_path, library)
    assert bot.chat.handle("volume", "500", chat()) == "Volume 200%"
    assert bot.chat.handle("volume", "abc", chat()).startswith("Usage")
    assert bot.chat.handle("repeat", "", chat()) == "Repeat on"
    assert bot.chat.handle("repeat", "off", chat()) == "Repeat off"
    bot.chat.handle("play", "rhapsody", chat())
    assert bot.chat.handle("remove", "2", chat()) == "No such entry."
    assert bot.chat.handle("remove", "1", chat()).startswith("Removed")
    assert bot.chat.handle("dance", "", chat()).startswith("Unknown command")


def test_state_survives_restart(tmp_path, library):
    bot = make_bot(tmp_path, library)
    bot.chat.handle("play", "rhapsody", chat())
    bot.chat.handle("play", "ga ga", chat())
    bot.chat.handle("volume", "80", chat())
    bot.playlist.resume_index = 1
    bot._save()
    data = json.loads((tmp_path / "data" / "state.json").read_text())
    assert data["current"] == 1 and data["volume"] == 80

    again = make_bot(tmp_path, library)
    assert [i.title for i in again.playlist.items] == ["Queen/Bohemian Rhapsody", "Queen/Radio Ga Ga"]
    assert again.playlist.resume_index == 1
    assert round(again.streamer.gain * 100) == 80
