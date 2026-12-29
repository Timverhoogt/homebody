"""Play radio on the paired dashboard. Real runtime, owner middleware and worker; no network or audio device."""

import threading
import time

import pytest
from test_owner_auth import ORIGIN
from test_owner_radio_stations import app, owner  # noqa: F401
from test_radio import Decoder

from homebody import radio

URL = "/api/audio/radio"
PLAY = {"action": "play"}


def until(condition):
    deadline = time.monotonic() + 3
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert condition()


@pytest.fixture
def idle(owner, monkeypatch):  # noqa: F811
    monkeypatch.setattr(radio, "GstRadioDecoder", Decoder)
    return owner


def test_play_needs_a_paired_owner_and_csrf(idle):
    r, client, headers = idle
    assert client.post(URL, headers={"Origin": ORIGIN}, json=PLAY).status_code == 403
    client.cookies.clear()
    assert client.post(URL, headers=headers, json=PLAY).status_code == 401
    assert r._radio is None


def test_play_uses_saved_station_and_can_restart_after_stop(idle):
    r, client, headers = idle
    client.post(URL, headers=headers, json={"action": "npo_radio_2"})
    r._publish_stop()
    for _ in range(2):  # An earlier Stop speaking must not block the button.
        body = client.post(URL, headers=headers, json=PLAY).json()
        assert body["active"] and body["station_id"] == "npo_radio_2"
        until(lambda: client.get(URL).json().get("state") == "playing")
        assert r._power_mode == "awake"
        assert client.post(URL, headers=headers, json=PLAY).status_code == 409  # already on
        stop = {"action": "stop", "session": body["session"]}
        assert client.post(URL, headers=headers, json=stop).json() == {"active": False}
        r._radio.thread.join(2)


def test_stop_reaches_a_radio_that_is_still_connecting(idle, monkeypatch):
    r, client, headers = idle
    release = threading.Event()

    def slow(rate, station):
        assert release.wait(3)
        return Decoder(rate)

    monkeypatch.setattr(radio, "GstRadioDecoder", slow)
    body = client.post(URL, headers=headers, json=PLAY).json()
    assert body["active"] and body["state"] == "connecting"
    assert client.post(URL, headers=headers, json={"action": "stop", "session": body["session"]}).status_code == 200
    release.set()
    r._radio.thread.join(2)
    assert not r._playback.samples and not client.get(URL).json()["active"]


def test_play_during_a_conversation_waits_and_never_ends_it(idle):
    r, client, headers = idle
    r._radio_voice_begin()
    assert client.post(URL, headers=headers, json=PLAY).json()["active"]
    until(lambda: r._radio._pending is None)
    assert not r._radio_handoff_ready() and r._radio.paused and not r._playback.samples
    r._radio_voice_end()
    assert r._playback.received.wait(2)


def test_failed_station_keeps_its_reason(idle, monkeypatch):
    r, client, headers = idle

    def offline(rate, station):
        raise radio.RadioFailure("decoder_start_failed")

    monkeypatch.setattr(radio, "GstRadioDecoder", offline)
    client.post(URL, headers=headers, json=PLAY)
    until(lambda: not client.get(URL).json()["active"])
    assert client.get(URL).json()["output_error"] == "Radio decoder could not start"


@pytest.mark.parametrize("folded,motors,status", [(True, False, 200), (False, False, 409), (True, True, 409)])
def test_standby_plays_only_when_safely_folded_and_never_wakes(idle, monkeypatch, folded, motors, status):
    r, client, headers = idle
    r._power_mode, r._head_safely_folded, r._motors_enabled = "standby", folded, motors
    monkeypatch.setattr(r, "_resume_playback_after_wake", lambda: None)
    response = client.post(URL, headers=headers, json=PLAY)
    assert response.status_code == status
    if status == 200:
        assert r._playback.received.wait(2)
    else:
        assert r._radio is None
    assert r._power_mode == "standby" and r._motors_enabled is motors


@pytest.mark.parametrize("block", ["kids", "meeting", "sleep", "workspace"])
def test_play_is_refused_where_radio_is_not_available(idle, block):
    r, client, headers = idle
    if block == "kids":
        r._kids_active = True
    elif block == "workspace":
        r._capability_profile = "agent"
    else:
        r._power_mode = block
    assert client.post(URL, headers=headers, json=PLAY).status_code in (409, 423)
    assert r._radio is None
