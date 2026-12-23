import threading
import time

from musicbot.media import QueueItem, ResolveError
from musicbot.playlist import Playlist
from musicbot.streamer import State


class FakeInput:
    needs_pacing = False

    def __init__(self, label):
        self.label = label


class FakeStreamer:
    def __init__(self):
        self.state = State.CONNECTED
        self.current_input = None
        self.started = []
        self.messages = []
        self.on_ended = lambda i, e: None

    def on_message(self, m):
        self.messages.append(m)

    def start_stream(self, audio):
        self.current_input = audio
        self.started.append(audio.label)
        self.state = State.STREAMING

    def stop_stream(self):
        self.current_input = None
        self.state = State.CONNECTED

    def finish(self, error=None):
        """Simulate the current input running out."""
        audio = self.current_input
        self.stop_stream()
        self.on_ended(audio, error)


def resolver(item):
    if item.location.startswith("bad"):
        raise ResolveError("nope")
    return FakeInput(item.location)


def wait_for(pred, timeout=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def make(*locations):
    s = FakeStreamer()
    p = Playlist(s, resolver=resolver)
    for loc in locations:
        p.add(QueueItem(loc))
    return s, p


def test_advances_and_stops_at_end():
    s, p = make("a", "b")
    p.play(0)
    assert wait_for(lambda: s.started == ["a"])
    s.finish()
    assert wait_for(lambda: s.started == ["a", "b"])
    s.finish()
    assert wait_for(lambda: not p.playing)


def test_repeat_wraps_around():
    s, p = make("a", "b")
    p.repeat = True
    p.play(1)
    assert wait_for(lambda: s.started == ["b"])
    s.finish()
    assert wait_for(lambda: s.started == ["b", "a"])


def test_unplayable_items_are_skipped():
    s, p = make("bad1", "a")
    p.play(0)
    assert wait_for(lambda: s.started == ["a"])
    assert any("Skipping" in m for m in s.messages)


def test_all_items_failing_stops_instead_of_spinning():
    s, p = make("bad1", "bad2")
    p.repeat = True
    p.play(0)
    assert wait_for(lambda: not p.playing)
    time.sleep(0.1)
    assert s.started == []
    assert any("could be played" in m for m in s.messages)


def test_input_ending_with_error_counts_as_failure():
    s, p = make("a", "b")
    p.play(0)
    assert wait_for(lambda: s.started == ["a"])
    s.finish(error="decoder exploded")
    assert wait_for(lambda: s.started == ["a", "b"])


def test_stop_and_foreign_inputs():
    s, p = make("a", "b")
    p.play(0)
    assert wait_for(lambda: s.started == ["a"])
    p.stop()
    assert not p.playing and s.current_input is None
    s.on_ended(FakeInput("pc audio"), None)  # not the playlist's input: ignored
    time.sleep(0.05)
    assert s.started == ["a"]


def test_removing_items_keeps_current_index_right():
    s, p = make("a", "b", "c")
    p.play(2)
    assert wait_for(lambda: s.started == ["c"])
    p.remove(0)
    assert p.current == 1 and p.items[p.current].location == "c"
    p.remove(1)  # removing the playing item stops playback
    assert not p.playing


def test_play_while_disconnected_stops():
    s, p = make("a")
    s.state = State.DISCONNECTED
    p.play(0)
    assert wait_for(lambda: not p.playing)
    assert s.started == []


def test_slow_resolve_is_superseded_by_a_newer_play():
    gate = threading.Event()

    def slow(item):
        if item.location == "slow":
            gate.wait(2)
        return FakeInput(item.location)

    s = FakeStreamer()
    p = Playlist(s, resolver=slow)
    p.add(QueueItem("slow"))
    p.add(QueueItem("fast"))
    p.play(0)
    p.play(1)
    assert wait_for(lambda: s.started == ["fast"])
    gate.set()
    time.sleep(0.1)
    assert s.started == ["fast"]  # the stale resolve didn't start "slow"


def test_enqueue_starts_only_when_idle():
    s, p = make()
    assert p.enqueue(QueueItem("a")) == (0, True)
    assert wait_for(lambda: s.started == ["a"])
    assert p.enqueue(QueueItem("b")) == (1, False)
    time.sleep(0.05)
    assert s.started == ["a"]


def test_interrupt_and_resume_after_reconnect():
    s, p = make("a", "b")
    p.play(1)
    assert wait_for(lambda: s.started == ["b"])
    s.stop_stream()  # connection dropped: the streamer stopped the input itself
    s.state = State.DISCONNECTED
    p.interrupt()
    assert not p.playing and p.resume_index == 1
    s.state = State.CONNECTED
    assert p.resume()
    assert wait_for(lambda: s.started == ["b", "b"])
    assert not p.resume()  # only once
