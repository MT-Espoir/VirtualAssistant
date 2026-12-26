"""Unit tests for src/runtime/audio.py (AudioChannelArbiter & half-duplex helpers)."""

import threading
import time

from runtime.audio import AudioChannelArbiter, NO_INPUT, reply_and_idle


class _DummySynth:
    def __init__(self, events):
        self.events = events

    def speak_sync(self, text):
        self.events.append(("speak", text))


class _DummyRecorder:
    def __init__(self, events):
        self.events = events

    def discard_buffered(self, max_s):
        self.events.append(("flush", max_s))

    def reset(self):
        self.events.append(("reset",))


class _DummyBus:
    def __init__(self, events):
        self.events = events

    def emit(self, **kwargs):
        self.events.append(("emit", kwargs.get("state")))

    def emit_debug(self, *args, **kwargs):
        pass


def test_arbiter_waits_without_sleep_and_skips_when_user_just_spoke():
    states = []
    arbiter = AudioChannelArbiter(
        on_state_change=lambda l, s: states.append((l, s)),
        no_input=NO_INPUT,
    )
    listening = threading.Event()
    release = threading.Event()

    def listen():
        listening.set()
        release.wait(1.0)
        return "user speech"

    t_listen = threading.Thread(target=lambda: arbiter.next_input(listen))
    t_listen.start()
    assert listening.wait(1.0)
    assert arbiter.is_listening is True

    results = []
    t_present = threading.Thread(
        target=lambda: results.append(arbiter.present("cue", lambda: results.append("spoken")))
    )
    t_present.start()
    time.sleep(0.02)
    release.set()
    t_listen.join(1.0)
    t_present.join(1.0)

    assert results == [False]
    assert arbiter.is_listening is False
    assert (True, False) in states
    assert (False, False) in states


def test_arbiter_presents_after_empty_listen_and_tracks_speaking():
    states = []
    arbiter = AudioChannelArbiter(
        on_state_change=lambda l, s: states.append((l, s)),
        no_input=NO_INPUT,
    )
    assert arbiter.next_input(lambda: NO_INPUT) is NO_INPUT

    during = []

    def speak():
        during.append((arbiter.is_listening, arbiter.is_speaking))

    assert arbiter.present("cue", speak) is True
    assert during == [(False, True)]
    assert arbiter.is_speaking is False
    assert (False, True) in states


def test_arbiter_cancel_prevents_waiting_presentation():
    arbiter = AudioChannelArbiter()
    listening = threading.Event()
    release = threading.Event()
    cancelled = []

    t_listen = threading.Thread(
        target=lambda: arbiter.next_input(lambda: (listening.set(), release.wait(1.0), NO_INPUT)[2])
    )
    t_listen.start()
    assert listening.wait(1.0)

    results = []
    t_present = threading.Thread(
        target=lambda: results.append(arbiter.present("tok-1", lambda: results.append("spoken")))
    )
    t_present.start()
    time.sleep(0.02)
    arbiter.cancel("tok-1", lambda: cancelled.append(True))
    release.set()
    t_listen.join(1.0)
    t_present.join(1.0)

    assert cancelled == [True]
    assert results == [False]


def test_reply_and_idle_orders_speak_flush_idle():
    events = []
    synth = _DummySynth(events)
    bus = _DummyBus(events)
    recorder = _DummyRecorder(events)

    reply_and_idle(synth, bus, (recorder, object()), "xin chao", "happy")

    names = [e[0] for e in events]
    assert names == ["emit", "speak", "flush", "reset", "emit"]
    assert events[0] == ("emit", "speaking")
    assert events[-1] == ("emit", "idle")
