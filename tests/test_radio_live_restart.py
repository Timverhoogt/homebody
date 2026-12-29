"""Radio requests spoken one after another in a single GPT-Live conversation; silent and synthetic."""

import logging
import threading
import time
from dataclasses import replace

import numpy as np
import pytest
from test_everyday_runtime import runtime
from test_live_voice import FakeLiveSession, LiveHarness
from test_radio import Output, install_fake_decoder

from companion.look_intent import asks_about_radio
from homebody.config import AppConfig
from homebody.everyday_runtime import EverydayCallbackScope
from homebody.realtime_client import RealtimeEvent


def say(words):
    return RealtimeEvent("session.input_transcript.delta", {"delta": words})


def call(number, name, **arguments):
    return RealtimeEvent("everyday.tool_call", {"call_id": f"c{number}", "name": name, "arguments": arguments})


def converse(monkeypatch, steps):
    """Run the real Live loop against the real radio runtime; a callable step acts between events."""
    install_fake_decoder(monkeypatch)
    r, _ = runtime()
    r._playback, r._output_sample_rate = Output(), 48000
    results, closed = [], threading.Event()
    session = FakeLiveSession([])
    session.send_everyday_result = lambda call_id, result: results.append(result)
    harness = LiveHarness(session)
    harness._radio_handoff_ready = lambda: False  # keep one conversation open for every step
    for name in ("everyday_tool_fence", "launch_everyday_tool", "_radio_authority", "_radio_defer_handoff"):
        setattr(harness, name, getattr(r, name))
    remaining = list(steps)

    def frame():
        calls = sum(isinstance(s, RealtimeEvent) and s.type == "everyday.tool_call" for s in steps[: len(steps) - len(
            remaining)])
        deadline = time.monotonic() + 3
        while len(results) < calls and time.monotonic() < deadline:
            time.sleep(0.005)
        if not remaining:
            harness.stop_event.set()
        elif isinstance(remaining[0], RealtimeEvent):
            session.script.append([remaining.pop(0)])
        else:
            remaining.pop(0)(r)
        return np.zeros(160, dtype=np.float32)

    harness._read_16k_frame = frame
    r._radio_voice_begin()
    fence = replace(r.everyday_tool_fence(closed), live=True)
    try:
        harness._live_loop(AppConfig(api_key="k", conversation_mode="live"), session, [], "everyday", 1,
                           original_fence=fence, look_authority=lambda: True, camera_current=lambda: True)
    finally:
        r._stop_radio()
        if r._radio is not None:
            r._radio.thread.join(2)
    return results


def test_radio_starts_again_after_a_spoken_stop_in_the_same_conversation(monkeypatch):
    results = converse(monkeypatch, [
        say("zet de radio uit"), call(1, "stop_reachy_radio"),
        say("doe de radio aan"), call(2, "start_reachy_radio"),
        say("stop de radio"), call(3, "stop_reachy_radio"), lambda r: r._radio.thread.join(2),
        say("toch weer aan, radio 2"), call(4, "start_reachy_radio", station="npo_radio_2"),
    ])
    assert [r["ok"] for r in results] == [True] * 4, results
    assert results[-1]["station_id"] == "npo_radio_2"


def test_station_can_change_while_the_new_radio_waits_for_the_conversation(monkeypatch):
    results = converse(monkeypatch, [
        say("zet lo-fi aan"), call(1, "start_reachy_radio", station="lofi"),
        say("nee, doe maar radio 2"), call(2, "start_reachy_radio", station="npo_radio_2"),
    ])
    assert [r["ok"] for r in results] == [True, True] and results[1]["station_id"] == "npo_radio_2"


def test_a_stop_after_the_words_still_wins(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, "homebody.runtime"):
        results = converse(monkeypatch, [
            say("zet de radio aan"), lambda r: r._stop_radio(), call(1, "start_reachy_radio"),
        ])
    assert results[0]["ok"] is False
    assert "tool=start_reachy_radio reason=This radio request was superseded" in caplog.text
    assert "zet de radio aan" not in caplog.text


LOOKED = threading.Event()
LOOKED.set()


@pytest.mark.parametrize("words", ["Doe de radio aan.", "Zet de radio aan op de KEF.", "Kun je de radio aanzetten?",
                                   "Start de radio", "Play radio 2 on the KEF", "Zet wat muziek op",
                                   "Doe de radio uit"])
def test_natural_radio_words_work_after_a_look(words):
    tool = "stop_reachy_radio" if words.endswith("uit") else "start_reachy_radio"
    assert asks_about_radio(words) and not EverydayCallbackScope(words, LOOKED).refusal(tool, {})
    assert EverydayCallbackScope(words, LOOKED).refusal("set_reachy_volume", {"volume": 90})


@pytest.mark.parametrize("words", ["", "Wat staat hier?", "Zet de radio niet aan", "Er staat 'zet de radio aan'",
                                   "Zet morgen de radio aan", "Hij zegt dat de radio aan moet"])
def test_text_in_view_or_unclear_words_never_start_the_radio_after_a_look(words):
    assert EverydayCallbackScope(words, LOOKED).refusal("start_reachy_radio", {})


def test_explicit_bluetooth_never_falls_back_after_a_look():
    scope = EverydayCallbackScope("Zet de radio aan via bluetooth", LOOKED)
    assert scope.refusal("start_reachy_radio", {})
    assert not scope.refusal("start_reachy_radio", {"output": "bluetooth"})
