"""Owner-only A2DP selection, stereo playback and cancellation; no physical devices."""

import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from test_owner_auth import ORIGIN
from test_owner_radio_stations import START, URL, owner  # noqa: F401
from test_owner_volume import app  # noqa: F401
from test_radio import Decoder, finish

from homebody import config, radio

SELECT = URL + "/output"
ADAPTER = "/org/bluez/hci0"
DEVICE = ADAPTER + "/dev_12_34_56_78_9A_BC"
PCM = "/org/bluealsa/hci0/dev_12_34_56_78_9A_BC/a2dpsrc/sink"
SINK = "0000110b-0000-1000-8000-00805f9b34fb"


def test_output_protected_before_pairing(app):  # noqa: F811
    assert app[1].get(SELECT).status_code == 401


class Bus:
    def __init__(self):
        self.speaker = {"Alias": "KEF EGG", "Address": "12:34:56:78:9A:BC", "Paired": True,
                        "Bonded": True, "UUIDs": [SINK], "Connected": False, "Adapter": ADAPTER}
        self.pcm = {"Device": DEVICE, "Mode": "sink", "Transport": "A2DP-source", "Sampling": 44100,
                    "Channels": 2, "Format": 0x8210}
        self.calls = []
        self.connected = False
        self.opened = threading.Event()
        self.read, self.write = os.pipe()
        self.client, self.server = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        os.set_blocking(self.read, False)
        self.server.settimeout(1)

    def objects(self, service):
        if service == "org.bluez":
            adapter = {"Address": "11:22:33:44:55:66", "Powered": True}
            return {ADAPTER: {"org.bluez.Adapter1": adapter, "org.bluez.Media1": {}},
                    DEVICE: {"org.bluez.Device1": self.speaker}}
        assert service == "org.bluealsa"
        return {PCM: {"org.bluealsa.PCM1": self.pcm}} if self.connected else {}

    def connect(self, path):
        self.calls.append(("connect", path))
        self.connected = True

    def open(self, path):
        self.calls.append(("open", path))
        self.opened.set()
        return os.dup(self.write), self.client.dup()

    def close(self):
        self.client.close()
        self.server.close()
        if self.read >= 0:
            os.close(self.read)
        os.close(self.write)


@pytest.fixture
def bus(monkeypatch):
    from homebody import bluetooth_radio

    mock = Bus()
    monkeypatch.setattr(bluetooth_radio, "SystemBus", lambda *a: mock)
    yield mock
    mock.close()


def choose(client, headers):
    result = client.get(SELECT)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    choices = result.json()["speakers"]
    assert len(choices) == 1 and choices[0]["name"] == "KEF EGG" and "12:34:" not in result.text
    token = choices[0]["id"]
    assert client.post(SELECT, headers=headers, json={"output": token}).status_code == 200
    return token


def test_only_idle_paired_owner_selects_known_output(owner, bus):  # noqa: F811
    r, client, headers = owner
    assert client.post(SELECT, headers={"Origin": ORIGIN}, json={"output": "reachy"}).status_code == 403
    for payload in ({"output": DEVICE}, {"output": "default"}, {"output": "reachy", "path": PCM}):
        assert client.post(SELECT, headers=headers, json=payload).status_code == 422
    assert client.post(SELECT, headers=headers, json={"output": "f" * 32}).status_code == 409
    token = choose(client, headers)
    assert config.load_config().radio_output == token
    assert client.get(URL).json()["speaker"] == "KEF EGG"
    assert not bus.calls and r._radio is None
    assert "radio_output" not in config.load_config().redacted_dict()
    assert "KEF EGG" not in client.get("/api/status").text
    bus.speaker["Paired"] = False
    assert not client.get(SELECT).json()["speakers"]
    assert client.post(SELECT, headers=headers, json={"output": "reachy"}).status_code == 200
    r._kids_active = True
    assert client.get(SELECT).status_code in (409, 423)
    assert client.post(SELECT, headers=headers, json={"output": token}).status_code in (409, 423)
    assert config.load_config().radio_output == "reachy"


@pytest.mark.parametrize("change", [{"UUIDs": []}, {"Paired": False}, {"Bonded": False}, {"Paired": 1}])
def test_only_bonded_audio_sinks(owner, bus, change):  # noqa: F811
    bus.speaker.update(change)
    assert not owner[1].get(SELECT).json()["speakers"] and not bus.calls


def test_real_worker_stereo_handoff_stop_no_sdk_output(owner, bus, monkeypatch):  # noqa: F811
    r, client, headers = owner
    choose(client, headers)
    starts = []

    class Stereo(Decoder):
        def __init__(self, rate, station, *, channels):
            starts.append((rate, channels, station))
            super().__init__(rate)

        def read(self):
            block = super().read()
            return np.column_stack((block, -block)).ravel()

    def drop():
        assert bus.server.recv(8) == b"Drop"
        bus.server.send(b"OK")

    monkeypatch.setattr(radio, "GstRadioDecoder", Stereo)
    r._radio_voice_begin()
    assert r.execute_everyday_tool(START, {})["ok"]
    assert starts == [(44100, 2, "lofi")] and bus.calls == [("connect", DEVICE), ("open", PCM)]
    with pytest.raises(BlockingIOError):
        os.read(bus.read, 16)
    state = client.get(URL).json()
    assert state["speaker"] == "KEF EGG" and not state["can_move"]
    for mode in ("still", "gentle"):
        body = {"action": mode, "session": state["session"]}
        assert client.post(URL, headers=headers, json=body).status_code == 409
    assert client.post(SELECT, headers=headers, json={"output": "reachy"}).status_code == 409
    r._radio_voice_end()
    import select

    assert select.select([bus.read], [], [], 2)[0]
    audio = np.frombuffer(os.read(bus.read, 8192), dtype="<i2").reshape(-1, 2)
    assert len(audio) and np.all(audio[:, 0] > 0) and np.all(audio[:, 0] == -audio[:, 1])
    with ThreadPoolExecutor(1) as pool:
        reply = pool.submit(drop)
        r._radio_voice_begin()
        reply.result()
    assert not r._playback.samples and not r._playback.clears
    assert client.post(URL, headers=headers, json={"action": "stop", "session": state["session"]}).status_code == 200
    finish(r._radio)
    assert not r._radio.error


def test_missing_or_changed_speaker_never_falls_back(owner, bus, monkeypatch):  # noqa: F811
    r, client, headers = owner
    choose(client, headers)
    bus.speaker["Bonded"] = False
    monkeypatch.setattr(radio, "GstRadioDecoder", lambda *a, **k: pytest.fail("must not decode"))
    result = r.execute_everyday_tool(START, {})
    assert not result["ok"] and "Bluetooth" in result["error"] and "12:34" not in result["error"]
    assert not bus.calls and not r._playback.samples


def test_stop_during_bluetooth_connect_cannot_open_or_decode(owner, bus, monkeypatch):  # noqa: F811
    r, client, headers = owner
    choose(client, headers)
    held, release = threading.Event(), threading.Event()

    def connect(path):
        held.set()
        assert release.wait(3)
        bus.connected = True

    bus.connect = connect
    monkeypatch.setattr(radio, "GstRadioDecoder", lambda *a, **k: pytest.fail("late decode"))
    with ThreadPoolExecutor(1) as pool:
        start = pool.submit(r.execute_everyday_tool, START, {})
        try:
            assert held.wait(1)
            session = client.get(URL).json()["session"]
            assert client.post(URL, headers=headers, json={"action": "stop", "session": session}).status_code == 200
            assert not start.result(1)["ok"]
        finally:
            release.set()
    finish(r._radio)
    assert not bus.opened.is_set() and not r._playback.samples


@pytest.mark.parametrize("method", ["get", "post"])
def test_revoked_owner_cannot_read_or_save_after_waiting_for_audio(owner, bus, monkeypatch, method):  # noqa: F811
    from homebody import bluetooth_radio

    _, client, headers = owner
    token = client.get(SELECT).json()["speakers"][0]["id"]
    held, release = threading.Event(), threading.Event()
    choices = bluetooth_radio.choices

    def delayed():
        held.set()
        assert release.wait(3)
        return choices()

    monkeypatch.setattr(bluetooth_radio, "choices", delayed)
    with ThreadPoolExecutor(1) as pool:
        args = {"json": {"output": token}} if method == "post" else {}
        pending = pool.submit(client.request, method, SELECT, headers=headers, **args)
        try:
            assert held.wait(1)
            assert client.post("/api/owner/logout", headers=headers, json={}).status_code == 200
        finally:
            release.set()
        reply = pending.result(2)
    assert reply.status_code == 401 and "KEF EGG" not in reply.text
    assert config.load_config().radio_output == "reachy" and not bus.calls


@pytest.mark.parametrize("change", [{"Channels": 1}, {"Sampling": 16000}, {"Format": 0}])
def test_unsupported_pcm_cannot_open(owner, bus, change):  # noqa: F811
    r, client, headers = owner
    choose(client, headers)
    bus.pcm.update(change)
    result = r.execute_everyday_tool(START, {})
    assert not result["ok"] and "Bluetooth" in result["error"]
    assert not bus.opened.is_set() and not r._playback.samples


def test_disconnected_during_playback_stops_without_rerouting(owner, bus, monkeypatch):  # noqa: F811
    import select

    r, client, headers = owner
    choose(client, headers)

    class Stereo(Decoder):
        def __init__(self, rate, station, *, channels):
            super().__init__(rate * channels, station)

    monkeypatch.setattr(radio, "GstRadioDecoder", Stereo)
    assert r.execute_everyday_tool(START, {})["ok"]
    assert select.select([bus.read], [], [], 2)[0] and os.read(bus.read, 16)
    os.close(bus.read)
    bus.read = -1
    assert bus.server.recv(8) == b"Drop"
    bus.server.send(b"OK")
    r._radio.thread.join(2)
    assert not r._radio.thread.is_alive() and r._radio.error_code == "bluetooth_failed"
    state = client.get(URL).json()
    assert not state["active"] and "Bluetooth" in state["output_error"]
    assert not r._playback.samples and not r._playback.clears
    assert bus.calls == [("connect", DEVICE), ("open", PCM)]
    assert client.post(SELECT, headers=headers, json={"output": "reachy"}).status_code == 200
    assert "output_error" not in client.get(URL).json()


@pytest.mark.parametrize("output,name", [("reachy", "Old speaker"), ("1" * 32, ""), ("1" * 32, " ")])
def test_empty_speaker_name_only_for_reachy(output, name):
    with pytest.raises(ValueError):
        config.AppConfig(radio_output=output, radio_output_name=name).validate()

VOLUME = URL + "/volume"


def test_radio_gain_is_private_idle_and_bound_to_the_selected_output(owner, bus):  # noqa: F811
    r, client, headers = owner
    token = choose(client, headers)
    level = {"output": token, "session": "", "volume": 25}
    state = client.get(URL).json()
    assert state["bluetooth_volume"] == 50 and state["output_id"] == token
    assert client.post(VOLUME, headers={"Origin": ORIGIN}, json=level).status_code == 403
    for value in (True, "20", 101, -1, 0.1):
        assert client.post(VOLUME, headers=headers, json={**level, "volume": value}).status_code == 422
        with pytest.raises(ValueError):
            config.AppConfig(radio_bluetooth_volume=value).validate()
    for key in ("output", "session"):
        assert client.post(VOLUME, headers=headers, json={**level, key: "f" * 32}).status_code == 409
    assert client.post(VOLUME, headers=headers, json=level).json()["bluetooth_volume"] == 25
    assert config.load_config().radio_bluetooth_volume == 25
    assert "radio_bluetooth_volume" not in config.load_config().redacted_dict()
    assert token not in client.get("/api/status").text
    assert not bus.calls and r._radio is None
    assert client.post(SELECT, headers=headers, json={"output": "reachy"}).status_code == 200
    assert client.post(VOLUME, headers=headers, json=level).status_code == 409
    assert "bluetooth_volume" not in client.get(URL).json()
    assert not r.execute_everyday_tool(START, {"output": "bluetooth"})["ok"]
    assert not bus.calls and r._radio is None


@pytest.mark.parametrize("words,partial", [
    ("Play the radio on the Bluetooth speaker", {}),
    ("Zet de radio aan via Bluetooth", {}),
    ("Zet NPO Radio 2 aan via bluetooth", {"station": "npo_radio_2"}),
])
def test_callback_cannot_drop_requested_bluetooth(owner, monkeypatch, words, partial):  # noqa: F811
    from homebody.everyday_runtime import EverydayCallbackScope

    r, _, _ = owner
    scope = EverydayCallbackScope(words)
    assert config.load_config().radio_output == "reachy"
    monkeypatch.setattr(radio, "RadioPlayer", lambda *a, **kw: pytest.fail("Wrong speaker admitted"))
    result = r.execute_everyday_callback(START, partial, scope=scope)
    assert not result["ok"] and "Bluetooth" in result["error"]
    replies = []
    assert r.launch_everyday_tool(
        START, partial, scope=scope, fence=r.everyday_tool_fence(), call_id="missing-output",
        deliver=replies.append, is_current=lambda: True,
    ) is None
    assert replies == [result] and r._radio is None
    proper = {**partial, "output": "bluetooth"}
    assert not scope.refusal(START, proper)
    assert not r.execute_everyday_callback(START, proper, scope=scope)["ok"]
    assert not EverydayCallbackScope("Turn on the radio").refusal(START, {})
    assert not scope.refusal("stop_reachy_radio", {})


@pytest.mark.parametrize("args", [{}, {"output": "bluetooth"}])
def test_saved_route_actual_stereo_gain_and_stale_stop(owner, bus, args, monkeypatch):  # noqa: F811
    import queue

    from homebody import bluetooth_radio

    r, client, headers = owner
    token = choose(client, headers)
    writes = queue.Queue()

    class SilentStereo:
        rate = 48000

        def push(self, pcm, interrupted):
            writes.put(pcm.copy())

        def clear(self):
            pass

        def close(self):
            pass

    def open_selected(output, current):
        assert current() and output == token
        return SilentStereo()

    monkeypatch.setattr(bluetooth_radio, "open_speaker", open_selected)
    monkeypatch.setattr(radio, "GstRadioDecoder", lambda rate, station, channels: Decoder(rate * channels))
    payload = {"session": "", "output": token, "volume": 25}
    assert client.post(VOLUME, headers=headers, json=payload).status_code == 200
    r._radio_voice_begin()
    result = r.execute_everyday_tool(START, args)
    assert result["ok"] and "KEF EGG" not in str(result) and token not in str(result)
    try:
        player = r._radio
        session = client.get(URL).json()["session"]
        assert client.post(VOLUME, headers=headers, json=payload).status_code == 409
        r._radio_voice_end()
        assert np.allclose(writes.get(timeout=2), 0.05)
        for volume in (0, 100, 40):
            payload.update(session=session, volume=volume)
            result = client.post(VOLUME, headers=headers, json=payload).json()
            assert result["bluetooth_volume"] == volume and result["session"] == session
            # A slow request can leave any number of pre-save buffers in the test sink.
            # Finish the in-flight push, then require the very next buffer to use this gain.
            with player.push_lock:
                while not writes.empty():
                    writes.get_nowait()
            assert np.allclose(writes.get(timeout=2), 0.2 * volume / 100)
            assert r._radio is player and not r._playback.samples
        assert client.post(URL, headers=headers, json={"session": session, "action": "stop"}).status_code == 200
        assert client.post(VOLUME, headers=headers, json={**payload, "volume": 99}).status_code == 409
        assert config.load_config().radio_bluetooth_volume == 40
    finally:
        finish(r._radio)
