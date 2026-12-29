"""Owner and voice station choices. No network, motor or audio-device access."""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from test_owner_auth import ORIGIN
from test_owner_volume import app, paired  # noqa: F401
from test_radio import Decoder, Output, finish

from companion.everyday_manifest import validate_local_arguments
from companion.look_intent import direct_action_intent
from homebody import config, radio
from homebody.audio import EndpointResult
from homebody.everyday_runtime import EverydayCallbackScope
from homebody.household_client import HouseholdRobotExecutor

URL = "/api/audio/radio"
START = "start_reachy_radio"
NPO = "npo_radio_2"


@pytest.mark.parametrize("words,station", [
    ("Zet NPO Radio 2 aan", NPO), ("Speel Radio twee", NPO), ("Play NPO Radio Two", NPO),
    ("Switch to Radio 2", NPO), ("Zet de radio op NPO Radio 2", NPO), ("Play lo-fi radio", "lofi"),
    ("Schakel over naar lo-fi", "lofi"), ("Zet lofi aan", "lofi"),
])
def test_spoken_station(words, station):
    args = {"station": station}
    assert direct_action_intent(words) == (START, args)
    assert direct_action_intent(f'"{words}"') is None
    assert direct_action_intent("don't " + words) is None
    assert validate_local_arguments(START, args) == args


@pytest.mark.parametrize("value", ["radio3", "https://example.invalid/audio", "", None, 2, True, [NPO]])
def test_fixed_station_ids_only(value):
    with pytest.raises(ValueError):
        validate_local_arguments(START, {"station": value})
    with pytest.raises(ValueError):
        config.AppConfig(radio_station=value).validate()


@pytest.fixture
def owner(app, tmp_path, monkeypatch):  # noqa: F811
    robot, client, headers, mixer = paired(app)
    r = robot._runtime
    monkeypatch.setattr(config, "default_config_path", lambda: tmp_path / "settings.json")
    config.save_config(r.config_loader())
    r.config_loader = config.load_config
    r._power_mode = "awake"
    r._motors_enabled = True
    r._accept_wake_turn()
    r._playback = Output()
    yield r, client, headers
    if r._radio is not None:
        finish(r._radio)
    assert not mixer.writes


def test_preset_does_not_play_or_wake(owner):
    r, client, headers = owner
    body = {"action": NPO}
    assert client.get(URL).json() == {"active": False, "default_station": "lofi"}
    assert client.post(URL, headers={"Origin": ORIGIN}, json=body).status_code == 403
    assert client.post(URL, headers=headers, json={"action": "other"}).status_code == 422
    assert client.post(URL, headers=headers, json={**body, "url": "https://example.invalid"}).status_code == 422
    assert client.post(URL, headers=headers, json={**body, "session": "1" * 32}).status_code == 409
    assert client.post(URL, headers=headers, json=body).json() == {"active": False, "default_station": NPO}
    assert config.load_config().radio_station == NPO and "radio_station" not in config.load_config().redacted_dict()
    assert r._radio is None and not r._playback.samples and r._power_mode == "awake"
    r._kids_active = True
    assert client.post(URL, headers=headers, json={"action": "lofi"}).status_code in (409, 423)
    assert config.load_config().radio_station == NPO


def test_owner_retune_voice_override_and_default(owner, monkeypatch):
    r, client, headers = owner
    opened = []

    class Source(Decoder):
        def __init__(self, rate, station):
            super().__init__(rate)
            self.name = station
            opened.append(self)

        def read(self):
            return super().read() * (-1 if self.name == NPO else 1)

    monkeypatch.setattr(radio, "GstRadioDecoder", Source)
    assert r.execute_everyday_tool(START, {})["station_id"] == "lofi"
    assert r._playback.received.wait(1)
    player = r._radio
    session = client.get(URL).json()["session"]
    body = {"session": session, "action": NPO}
    assert client.post(URL, headers=headers, json={"action": NPO}).status_code == 409
    assert client.post(URL, headers=headers, json={**body, "session": "f" * 32}).status_code == 409
    result = client.post(URL, headers=headers, json=body).json()
    assert result["station"] == "NPO Radio 2" and result["station_id"] == result["default_station"] == NPO
    assert result["mode"] == "still" and result["session"] == session and player is r._radio
    assert opened[0].closed and r._playback.clears == 1
    r._playback.received.clear()
    assert r._playback.received.wait(1) and np.all(r._playback.samples[-1] < 0)
    assert r.execute_everyday_tool(START, {})["station_id"] == NPO and len(opened) == 2
    r._radio_voice_begin()
    count = len(r._playback.samples)
    assert r.execute_everyday_tool(START, {"station": "lofi"})["station_id"] == "lofi"
    assert r._radio_handoff_ready() and r._radio.paused and len(r._playback.samples) == count
    assert config.load_config().radio_station == NPO
    r._radio_voice_end()
    finish(player)
    assert r.execute_everyday_tool(START, {})["station_id"] == NPO
    assert [s.name for s in opened] == ["lofi", NPO, "lofi", NPO]


def test_stop_wins_during_station_connection(owner, monkeypatch):
    r, client, headers = owner
    entered, release = threading.Event(), threading.Event()

    def source(rate, station):
        if station == NPO:
            entered.set()
            assert release.wait(3)
        return Decoder(rate)

    monkeypatch.setattr(radio, "GstRadioDecoder", source)
    assert r.execute_everyday_tool(START, {})["ok"]
    session = r.owner_radio()["session"]
    results = []
    t = threading.Thread(target=lambda: results.append(client.post(URL, headers=headers,
                        json={"session": session, "action": NPO})))
    t.start()
    try:
        assert entered.wait(1)
        assert not r.change_radio("stop", session=session)["active"]
        size = len(r._playback.samples)
        t.join(1)
        assert not t.is_alive() and results[0].status_code == 409
        assert config.load_config().radio_station == "lofi"
    finally:
        release.set()
        t.join(2)
    r._radio.thread.join(1)
    assert len(r._playback.samples) == size and not r._radio.thread.is_alive()


def test_failed_retune_preserves_default_and_never_restarts(owner, monkeypatch):
    r, client, headers = owner
    started = []

    def source(rate, station):
        started.append(station)
        if station == NPO:
            raise RuntimeError("Private error detail")
        return Decoder(rate)

    monkeypatch.setattr(radio, "GstRadioDecoder", source)
    assert r.execute_everyday_tool(START, {})["ok"]
    session = r.owner_radio()["session"]
    stale = r.everyday_tool_fence()
    response = client.post(URL, headers=headers, json={"action": NPO, "session": session})
    assert response.status_code == 409 and "Private" not in response.text
    r._radio.thread.join(1)
    assert not r._radio.thread.is_alive() and not r.owner_radio()["active"]
    assert not r.execute_everyday_tool(START, {"station": NPO}, fence=stale)["ok"]
    assert config.load_config().radio_station == "lofi" and started == ["lofi", NPO]


def test_old_read_cannot_confirm_new_station(owner, monkeypatch):
    r, _, _ = owner
    reading, release_old, opening, release_new = (threading.Event() for _ in range(4))

    class Held(Decoder):
        def read(self):
            if reading.is_set() or not r._radio.ready.is_set():
                return super().read()
            reading.set()
            assert release_old.wait(3)
            return super().read()

    def source(rate, station):
        if station == NPO:
            opening.set()
            assert release_new.wait(3)
            return Decoder(rate)
        return Held(rate)

    monkeypatch.setattr(radio, "GstRadioDecoder", source)
    assert r.execute_everyday_tool(START, {})["ok"]
    try:
        assert reading.wait(1)
        ticket = r._radio.request_station(NPO)
        release_old.set()
        assert opening.wait(1) and not ticket.is_set() and not r._playback.samples
        with pytest.raises(RuntimeError):
            r._radio.request_station("lofi")
        release_new.set()
        assert r._radio.wait_ready(ticket)["station_id"] == NPO
    finally:
        release_old.set()
        release_new.set()


def test_station_admission_cannot_race_a_second_start(owner, monkeypatch):
    r, _, _ = owner
    monkeypatch.setattr(radio, "GstRadioDecoder", Decoder)
    starting, release, checked = (threading.Event() for _ in range(3))
    real_start = threading.Thread.start
    observed = []

    def hold_first(thread):
        if thread.name == "homebody-radio" and not starting.is_set():
            starting.set()
            assert release.wait(3)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", hold_first)
    starter = threading.Thread(target=lambda: r.execute_everyday_tool(START, {"station": NPO}))

    def check():
        observed.append(r.owner_radio()["active"])
        checked.set()

    reader = threading.Thread(target=check)
    starter.start()
    try:
        assert starting.wait(1)
        reader.start()
        # A concurrent request must not see an idle player between reservation and startup.
        checked.wait(0.2)
    finally:
        release.set()
        starter.join(2)
        reader.join(2)
    assert observed == [True]


@pytest.mark.parametrize("words", ["Switch to NPO Radio 2", "Turn on the radio"])
def test_pipeline_stop_during_recognition_cannot_reopen(owner, monkeypatch, words):
    r, client, headers = owner
    monkeypatch.setattr(radio, "GstRadioDecoder", Decoder)
    assert r.execute_everyday_tool(START, {})["ok"]
    first = r._radio
    session = r.owner_radio()["session"]
    r._radio_voice_begin()
    cfg = replace(r.config_loader(), conversation_mode="pipeline", continuous_conversation=False)
    replies = []

    def recognize(_audio):
        response = client.post(URL, headers=headers, json={"action": "stop", "session": session})
        assert response.status_code == 200
        first.thread.join(1)
        assert not first.thread.is_alive()
        return words

    bridge = SimpleNamespace(config=cfg, health=lambda: {}, last_stt_provider="fixture", transcribe=recognize,
                             synthesize=lambda _: SimpleNamespace(provider="fixture"), close=lambda: None)
    r._new_bridge_client = lambda _: bridge
    r._prewarm_robot_stt = r._play_asset = r._discard_audio = lambda _: None
    r._record_utterance = lambda _: EndpointResult(np.ones(160, dtype=np.float32), True, "end_silence", 0.01)
    r._play_response = lambda speech, text, **kw: replies.append(text) or False
    with r._voice_activity_lock:
        r._run_conversation(cfg)
    r._radio_voice_end()
    assert r._radio is first and not r.owner_radio()["active"]
    assert replies == ["That did not work, so nothing is confirmed."]
    assert r.execute_everyday_tool(START, {"station": NPO})["ok"]  # A fresh user request is still valid.


@pytest.fixture
def tuning(owner, monkeypatch):
    r, client, headers = owner
    entered, release = threading.Event(), threading.Event()

    class Source(Decoder):
        def __init__(self, rate, station):
            super().__init__(rate)
            self.station = station
            if station == NPO:
                entered.set()
                assert release.wait(5)

        def read(self):
            return np.full(self.rate // 5, -0.5, dtype=np.float32) if self.station == NPO else super().read()

    monkeypatch.setattr(radio, "GstRadioDecoder", Source)
    assert r.execute_everyday_tool(START, {})["ok"] and r._playback.received.wait(1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            yield r, client, headers, pool, entered, release
        finally:
            release.set()


def test_live_radio_stop_preempts_busy_worker(tuning):
    r, _, _, _, entered, release = tuning
    r._radio_voice_begin()
    result, stopped = [], []

    def launch(name, args, words, deliver):
        return r.launch_everyday_tool(name, args, fence=r.everyday_tool_fence(), call_id=name,
                                      is_current=lambda: True, deliver=deliver.append,
                                      scope=EverydayCallbackScope(transcript=words))

    worker = launch(START, {"station": NPO}, "Switch to NPO Radio 2", result)
    try:
        assert entered.wait(2)
        r._radio_defer_handoff()
        launch("stop_reachy_radio", {}, "Stop the radio", stopped)
        assert stopped[0]["ok"] and r._radio.cancelled.is_set()
        worker.join(1)
        assert result and not result[0]["ok"]
    finally:
        release.set()
        worker.join(2)
        r._radio_voice_end()
    assert not r.owner_radio()["active"] and not r._radio_handoff_ready()


@pytest.mark.parametrize("source", ["household", "dashboard"])
def test_revoked_station_request_never_plays_or_saves(tuning, source):
    r, client, headers, pool, entered, release = tuning
    if source == "household":
        executor = HouseholdRobotExecutor(r)
        work = pool.submit(executor.call, START, {"station": NPO}, "switch")
    else:
        body = {"session": r.owner_radio()["session"], "action": NPO}
        work = pool.submit(client.post, URL, headers=headers, json=body)
    assert entered.wait(2)
    if source == "household":
        config.save_config(replace(r.config_loader(), mcp_enabled=False))
    else:
        assert client.post("/api/owner/logout", headers=headers, json={}).status_code == 200
        assert client.get(URL).status_code == 401
    release.set()
    result = work.result(2)
    if source == "household":
        assert result["isError"]
    else:
        assert result.status_code == 401
    r._radio.thread.join(1)
    assert not any((sample < 0).any() for sample in r._playback.samples)
    assert not r.owner_radio()["active"] and config.load_config().radio_station == "lofi"
