"""Radio handoff and motion ownership without a microphone, speaker or robot."""

import numpy as np
import pytest
from test_live_voice import FakeLiveSession, LiveHarness, audio
from test_motion import FakeRobot

from companion.live_transport import LIVE_MODELS
from homebody.config import AppConfig
from homebody.motion import VoiceMotion
from homebody.realtime_client import RealtimeEvent


@pytest.mark.parametrize("tail,deadline", [(0.00015, 24), (0.03, 80)])
def test_live_continuous_pcm_cannot_starve_confirmed_radio(monkeypatch, tail, deadline):
    now = [100.0]
    monkeypatch.setattr("homebody.voice_live.time.monotonic", lambda: now[0])
    session = FakeLiveSession([
        [audio(2400)],
        [RealtimeEvent("bridge.delegation", {"state": "answered"}), audio(2400)],
        *[[audio(2400)] for _ in range(100)],
    ])
    levels = iter([0.1, 0.1] + [tail] * 100)
    session.audio_samples = lambda event: np.full(event.payload["n"], next(levels), dtype=np.float32)
    r = LiveHarness(session, stop_after=100)
    r._radio_handoff_ready = lambda: True
    original = r._read_16k_frame

    def advance():
        now[0] += 0.1
        return original()

    r._read_16k_frame = advance
    r._run_live_conversation(AppConfig(api_key="synthetic", barge_in_enabled=True))
    assert 3 <= r.loops < deadline
    assert r.pushed[:2] == [2400, 2400]
    assert session.order[-2:] == ["clear_audio", "close"]


@pytest.mark.parametrize("ready,result", [(False, True), (True, False)])
def test_no_tail_limit_before_both_radio_and_result(monkeypatch, ready, result):
    now = [100.0]
    monkeypatch.setattr("homebody.voice_live.time.monotonic", lambda: now[0])
    events = [[RealtimeEvent("bridge.delegation", {"state": "answered"})]] if result else []
    session = FakeLiveSession(events + [[audio(2400)] for _ in range(75)] + [[RealtimeEvent("session.closed", {})]])
    session.audio_samples = lambda event: np.zeros(event.payload["n"], dtype=np.float32)
    r = LiveHarness(session, stop_after=90)
    r._radio_handoff_ready = lambda: ready
    original = r._read_16k_frame

    def advance():
        now[0] += 0.1
        return original()

    r._read_16k_frame = advance
    r._run_live_conversation(AppConfig(api_key="synthetic", barge_in_enabled=True))
    assert len(r.pushed) == 75 and not session.script


def test_radio_gate_keeps_voice_callback_but_suppresses_radio_by_default():
    robot = FakeRobot()
    m = VoiceMotion(robot)
    m.speaking()
    emit = robot.offset_callbacks[0]
    offsets = (0.01,) * 6
    m.set_radio_motion("still")
    emit(offsets)
    assert not any(any(row) for row in robot.offset_commands)
    allowed = [True]
    m.set_radio_motion("gentle", lambda: allowed[0])
    emit(offsets)
    gentle = robot.offset_commands[-1][0]
    m.set_radio_motion("groovy", lambda: allowed[0])
    emit(offsets)
    assert 0 < gentle < robot.offset_commands[-1][0] <= offsets[0]
    m.set_radio_motion("still")
    assert robot.offset_commands[-1] == [0] * 6
    m.set_radio_motion("groovy", lambda: allowed[0])
    allowed[0] = False
    emit(offsets)
    assert robot.offset_commands[-1] == [0] * 6
    m.speaking()
    emit(offsets)
    assert robot.offset_commands[-1] == list(offsets)
    assert robot.wobbling_events == [True]


@pytest.mark.parametrize("model", ["gpt-live-1", "gpt-live-1.1", "gpt-live-1.2"])
def test_live_models_agree(model):
    AppConfig(live_model=model).validate()
    assert model in LIVE_MODELS
