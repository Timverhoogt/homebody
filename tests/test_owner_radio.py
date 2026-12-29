"""Owner controls are tied to the exact playing radio; no real media or motors."""

import pytest
from test_everyday_runtime import runtime
from test_motion import FakeRobot
from test_owner_auth import ORIGIN
from test_owner_volume import app, paired  # noqa: F401
from test_radio import Output, finish, install_fake_decoder

from companion.look_intent import direct_action_intent
from homebody import config
from homebody.everyday_runtime import EverydayCallbackScope
from homebody.motion import VoiceMotion

URL = "/api/audio/radio"


def start(r, monkeypatch):
    install_fake_decoder(monkeypatch)
    r._playback = Output()
    r._motion = VoiceMotion(FakeRobot())
    r._radio_voice_begin()
    r._motion.speaking()
    assert r.execute_everyday_tool("start_reachy_radio", {})["ok"]
    r._radio_voice_end()
    assert r._playback.received.wait(2)
    return r._motion.robot


@pytest.mark.parametrize("writer", ["household", "ha", "settings"])
def test_revoking_movement_stops_existing_tap_not_playback(app, monkeypatch, tmp_path, writer):  # noqa: F811
    from test_owner_household_setup import CHOICES

    from homebody.home_assistant import HermesHomeAssistantProvider

    robot, client, headers, _ = paired(app)
    r = robot._runtime
    monkeypatch.setattr(config, "default_config_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("homebody.main.load_config", config.load_config)
    config.save_config(config.AppConfig(radio_dance="gentle", home_assistant_enabled=True,
                                       home_assistant_controls_enabled=True))
    r.config_loader = config.load_config
    r._power_mode, r._motors_enabled = "awake", True
    r._accept_wake_turn()
    bot = start(r, monkeypatch)
    player = r._radio
    try:
        ha = HermesHomeAssistantProvider(r, config_loader=config.load_config, config_saver=config.save_config)

        def permission(enabled):
            if writer == "ha":
                assert ha.write("idle", enabled)
            elif writer == "household":
                body = {**CHOICES, "following_and_movement": enabled, "camera_on_request": False}
                assert client.post("/api/household/setup", headers=headers, json=body).status_code == 200
            else:
                body = {"robot_tools_enabled": enabled}
                assert client.post("/api/settings", headers=headers, json=body).status_code == 200

        emit = bot.offset_callbacks[0]
        emit((0.01,) * 6)
        assert bot.offset_commands[-1][0] > 0
        permission(False)
        emit((0.01,) * 6)  # No status poll is needed to enforce a saved revocation.
        assert bot.offset_commands[-1] == [0] * 6
        assert not r.owner_radio()["can_move"]
        permission(True)
        emit((0.01,) * 6)
        assert bot.offset_commands[-1] == [0] * 6 and r.owner_radio()["mode"] == "still"
        r._playback.received.clear()
        assert r._playback.received.wait(2) and r._radio is player and not r._playback.clears
    finally:
        finish(player)


def test_owner_can_upgrade_live_without_losing_radio_settings(app, monkeypatch, tmp_path):  # noqa: F811
    _, client, headers, _ = paired(app)
    monkeypatch.setattr(config, "default_config_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("homebody.main.load_config", config.load_config)
    config.save_config(config.AppConfig(radio_dance="gentle", conversation_mode="live", live_voice="cedar"))
    for model in ("gpt-live-1.1", "gpt-live-1.2"):
        response = client.post("/api/settings", headers=headers, json={"live_model": model})
        assert response.status_code == 200 and response.json()["config"]["live_model"] == model
        saved = config.load_config()
        assert (saved.live_model, saved.live_voice, saved.radio_dance) == (model, "cedar", "gentle")
        assert "radio_dance" not in saved.redacted_dict()
    bad = client.post("/api/settings", headers=headers, json={"live_model": "not-a-live-model"})
    assert bad.status_code == 400 and config.load_config().live_model == "gpt-live-1.2"


def test_radio_owner_controls(app, monkeypatch, tmp_path):  # noqa: F811
    assert app[1].get(URL).status_code == 401
    robot, client, headers, mixer = paired(app)
    r = robot._runtime
    monkeypatch.setattr(config, "default_config_path", lambda: tmp_path / "settings.json")
    config.save_config(r.config_loader())
    r.config_loader = config.load_config
    r._power_mode = "awake"
    r._motors_enabled = True
    r._accept_wake_turn()
    assert client.get(URL).json() == {"active": False, "default_station": "lofi"}
    bot = start(r, monkeypatch)
    p = r._radio
    try:
        response = client.get(URL)
        assert response.headers["cache-control"] == "no-store"
        status = response.json()
        assert status["active"] and status["mode"] == "still" and not status["audible_verified"]
        emit = bot.offset_callbacks[0]
        emit((0.01,) * 6)
        assert not bot.offset_commands
        old_fence = r.everyday_tool_fence()
        body = {"session": status["session"], "action": "gentle"}
        assert client.post(URL, headers={"Origin": ORIGIN}, json=body).status_code == 403
        assert client.post(URL, headers=headers, json={**body, "wake": True}).status_code == 422
        assert client.post(URL, headers=headers, json={**body, "session": "1" * 32}).status_code == 409
        assert client.post(URL, headers=headers, json=body).json()["mode"] == "gentle"
        assert config.load_config().radio_dance == "gentle"
        emit((0.01,) * 6)
        assert 0 < bot.offset_commands[-1][0] < 0.01
        assert r._radio is p and not p.paused and not r._playback.clears and not mixer.writes
        assert client.post(URL, headers=headers, json={**body, "action": "stop"}).json() == {"active": False}
        assert p.cancelled.is_set()
        before = len(bot.offset_commands)
        emit((0.02,) * 6)
        assert len(bot.offset_commands) == before
    finally:
        finish(p)
    assert r.execute_everyday_tool("start_reachy_radio", {})["ok"]
    try:
        assert client.get(URL).json()["mode"] == "gentle"
        assert client.post(URL, headers=headers, json=body).status_code == 409
        assert not r.execute_everyday_tool("set_reachy_radio_dance", {"mode": "groovy"}, fence=old_fence)["ok"]
        assert client.get(URL).json()["mode"] == "gentle"
        # Kids admission independently revokes the player; never race that with manual Stop.
        new_body = {**body, "session": client.get(URL).json()["session"]}
        r._kids_active = True
        assert client.post(URL, headers=headers, json=new_body).status_code in {409, 423}
        assert r._radio.cancelled.wait(1)
    finally:
        finish(r._radio)


@pytest.mark.parametrize("phrase,mode", [("Dance along!", "gentle"), ("Dans mee", "gentle"),
                                        ("Stop dancing", "still"), ("Stop met dansen", "still")])
def test_direct_radio_admission(phrase, mode):
    name = "set_reachy_radio_dance"
    assert direct_action_intent(phrase) == (name, {"mode": mode})
    scope = EverydayCallbackScope(phrase)
    assert not scope.refusal(name, {"mode": mode})
    assert scope.refusal("dance_reachy", {"style": "short"})
    assert scope.refusal("stop_reachy_radio", {})
    assert EverydayCallbackScope("hello").refusal(name, {"mode": mode})


def test_spoken_change_resumes_same_radio_and_does_not_save(monkeypatch):
    r, c = runtime()
    bot = start(r, monkeypatch)
    try:
        p = r._radio
        r._radio_voice_begin()
        result = r.execute_everyday_tool("set_reachy_radio_dance", {"mode": "gentle"})
        assert result["ok"] and r._radio_handoff_ready() and p.paused
        r._radio_voice_end()
        assert r._radio is p and not p.paused and c.radio_dance == "still"
        emit = bot.offset_callbacks[0]
        emit((0.01,) * 6)
        assert bot.offset_commands[-1][0] > 0
        assert r.execute_everyday_tool("set_reachy_radio_dance", {"mode": "still"})["ok"]
        emit((0.01,) * 6)
        assert bot.offset_commands[-1] == [0] * 6 and not p.cancelled.is_set()
    finally:
        finish(r._radio)


@pytest.mark.parametrize("block", ["standby", "folded", "no_torque", "no_motion", "no_permission"])
def test_motion_never_wakes_or_overrides_permissions(monkeypatch, block):
    r, c = runtime(radio_dance="groovy", robot_tools_enabled=block != "no_permission",
                   motion_enabled=block != "no_motion")
    if block == "folded":
        r._head_safely_folded = True
    if block == "no_torque":
        r._motors_enabled = False
    if block == "standby":
        r._power_mode, r._head_safely_folded, r._motors_enabled = "standby", True, False
    install_fake_decoder(monkeypatch)
    r._playback = Output()
    bot = FakeRobot()
    r._motion = VoiceMotion(bot)
    assert r.execute_everyday_tool("start_reachy_radio", {})["ok"]
    try:
        assert r._playback.received.wait(2)
        assert not r.execute_everyday_tool("set_reachy_radio_dance", {"mode": "groovy"})["ok"]
        assert not bot.targets and not bot.offset_commands and not bot.wobbling_events
    finally:
        finish(r._radio)
