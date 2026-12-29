"""Exercise the full Everyday surface with a synthetic owner/decoder only."""

import os
from pathlib import Path

import pytest
from test_speaker_volume_browser import browser_page, wait_ready  # noqa: F401


@pytest.mark.parametrize("width,scheme", [(390, "light"), (1440, "dark")])
def test_radio_card_owner_and_speaker(browser_page, width, scheme, tmp_path):  # noqa: F811
    page, volume, writes, _ = browser_page
    page.set_default_timeout(4000)
    page.set_viewport_size({"width": width, "height": 910})
    page.emulate_media(color_scheme=scheme)
    wait_ready(page)
    calls, held = [], []
    state = {"active": True, "session": "a" * 32, "mode": "still", "can_move": True,
             "station_id": "lofi", "default_station": "lofi",
             "state": "playing", "player_enqueued": True, "paused_for_voice": False}
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def radio(route):
        if route.request.method == "POST":
            args = route.request.post_data_json
            assert args["session"] == state["session"]
            assert route.request.headers["x-homebody-csrf"] == "fixture"
            calls.append(args["action"])
            if args["action"] == "groovy":
                held.append(route)
                return
            if args["action"] == "npo_radio_2":
                state.update(station_id="npo_radio_2", default_station="npo_radio_2")
            elif args["action"] == "stop":
                state["active"] = False
            else:
                state["mode"] = args["action"]
        route.fulfill(json=state)

    runtime = {"state": "waiting_for_wake_word", "power_mode": "awake", "agent": {"profile": "conversation"}}
    page.route("**/api/audio/radio", radio)
    page.route("**/api/status", lambda route: route.fulfill(json={
        "config": {"capability_profile": "conversation"}, "runtime": runtime,
    }))
    page.evaluate("document.getElementById('tab-dashboard').click()")
    card = page.locator("#radio-card")
    card.wait_for(state="visible")
    assert "62%" in card.inner_text() and not calls and not writes
    assert card.locator('[data-dance="still"]').get_attribute("aria-pressed") == "true"
    card.locator('[data-dance="gentle"]').click()
    page.locator('[data-dance="gentle"][aria-pressed="true"]').wait_for()
    card.locator('[data-station="npo_radio_2"]').click()
    card.locator('[data-station="npo_radio_2"][aria-pressed=true]').wait_for()
    assert card.locator('[data-dance="gentle"]').get_attribute("aria-pressed") == "true"
    page.click("#radio-up")
    page.wait_for_function("document.getElementById('radio-level').textContent.includes('67%')")
    assert writes == [{"volume": 67}] and calls == ["gentle", "npo_radio_2"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shots = Path(os.getenv("HOMEBODY_TEST_SCREENSHOTS", str(tmp_path)))
    shots.mkdir(parents=True, exist_ok=True)
    card.screenshot(path=str(shots / f"radio-{width}.png"))
    state.update(paused_for_voice=True, can_move=False)
    page.wait_for_function("document.getElementById('radio-state').textContent.includes('voice')")
    assert card.locator('[data-dance="groovy"]').is_disabled()
    runtime["kids_mode"] = {"locked": True}
    card.wait_for(state="hidden")
    runtime["kids_mode"] = {}
    state.update(session="b" * 32, paused_for_voice=False, can_move=True)
    page.reload()
    page.evaluate("document.getElementById('tab-dashboard').click()")
    card.wait_for(state="visible")
    # Even a pending preference write may not lock out Stop.
    card.locator('[data-dance="groovy"]').click()
    page.wait_for_function("document.querySelector('[data-dance=groovy]').disabled")
    page.click("#radio-stop")
    card.wait_for(state="hidden")
    assert held and calls == ["gentle", "npo_radio_2", "groovy", "stop"] and not errors
    held[0].fulfill(json={**state, "active": True, "mode": "groovy"})
    assert card.is_hidden()


def test_radio_idle_default_and_stop_while_tuning(browser_page, tmp_path):  # noqa: F811
    page, _, writes, _ = browser_page
    page.set_default_timeout(4500)
    page.set_viewport_size({"width": 390, "height": 910})
    wait_ready(page)
    calls, held = [], []
    state = {"active": False, "default_station": "lofi"}

    def radio(route):
        if route.request.method == "POST":
            args = route.request.post_data_json
            calls.append(args)
            if not state["active"]:
                state["default_station"] = args["action"]
            elif args["action"] == "stop":
                state["active"] = False
            else:
                held.append(route)
                return
        route.fulfill(json=state)

    page.route("**/api/audio/radio", radio)
    page.route("**/api/status", lambda route: route.fulfill(json={
        "config": {"capability_profile": "conversation"},
        "runtime": {"state": "waiting_for_wake_word", "power_mode": "standby", "agent": {"profile": "conversation"}},
    }))
    page.evaluate("document.getElementById('tab-dashboard').click()")
    preset, card = page.locator("#radio-preset"), page.locator("#radio-card")
    preset.locator('[data-station="lofi"][aria-pressed=true]').wait_for()
    assert not calls and card.is_hidden()
    preset.locator('[data-station="npo_radio_2"]').click()
    preset.locator('[data-station="npo_radio_2"][aria-pressed=true]').wait_for()
    assert calls == [{"action": "npo_radio_2"}] and card.is_hidden() and not writes
    shots = Path(os.getenv("HOMEBODY_TEST_SCREENSHOTS", str(tmp_path)))
    shots.mkdir(parents=True, exist_ok=True)
    preset.screenshot(path=str(shots / "radio-idle.png"))
    page.reload()
    page.evaluate("document.getElementById('tab-dashboard').click()")
    preset.locator('[data-station="npo_radio_2"][aria-pressed=true]').wait_for()
    session = "c" * 32
    state.update(active=True, station_id="npo_radio_2", session=session, mode="still", can_move=False,
                 state="playing", player_enqueued=True, paused_for_voice=False)
    card.locator('[data-station="lofi"]').click()
    page.wait_for_function("document.querySelector('#radio-card [data-station=lofi]').disabled")
    assert preset.is_hidden()
    page.click("#radio-stop")
    card.wait_for(state="hidden")
    assert len(calls) == 3 and calls[-2:] == [{"action": a, "session": session} for a in ("lofi", "stop")]
    held[0].fulfill(json={**state, "active": True, "station_id": "lofi"})
    preset.locator('[data-station="npo_radio_2"][aria-pressed=true]').wait_for()
    assert card.is_hidden() and not writes


@pytest.mark.parametrize("width,scheme", [(360, "light"), (768, "dark"), (1440, "light")])
def test_play_button_starts_and_explains_a_refusal(browser_page, width, scheme, tmp_path):  # noqa: F811
    page, _, writes, _ = browser_page
    page.set_default_timeout(4500)
    page.set_viewport_size({"width": width, "height": 910})
    page.emulate_media(color_scheme=scheme)
    wait_ready(page)
    calls = []
    state = {"active": False, "default_station": "npo_radio_2", "speaker": "KEF EGG", "output_id": "c" * 32,
             "bluetooth_volume": 69}
    refusal = {"detail": "Reachy is still moving to Standby. Try again in a moment"}

    def radio(route):
        if route.request.method == "POST":
            args = route.request.post_data_json
            calls.append(args)
            if len(calls) == 1:
                return route.fulfill(status=409, json=refusal)
            if args["action"] == "play":
                state.update(active=True, session="a" * 32, mode="still", can_move=False, station_id="npo_radio_2",
                             state="connecting", player_enqueued=False, paused_for_voice=False)
            else:
                state["active"] = False
        route.fulfill(json=state)

    page.route("**/api/audio/radio", radio)
    page.route("**/api/status", lambda route: route.fulfill(json={
        "config": {"capability_profile": "conversation"},
        "runtime": {"state": "waiting_for_wake_word", "power_mode": "standby", "agent": {"profile": "conversation"}},
    }))
    page.evaluate("document.getElementById('tab-dashboard').click()")
    play, note = page.locator("#radio-play"), page.locator("#radio-preset-note")
    page.wait_for_function("!document.getElementById('radio-play').disabled")
    assert not calls and play.bounding_box()["height"] >= 48
    shots = Path(os.getenv("HOMEBODY_TEST_SCREENSHOTS", str(tmp_path)))
    shots.mkdir(parents=True, exist_ok=True)
    page.locator("#radio-preset").screenshot(path=str(shots / f"radio-play-{width}.png"))
    play.click()
    page.wait_for_function("document.getElementById('radio-preset-note').textContent.includes('still moving')")
    page.wait_for_timeout(3500)  # A status poll must not wipe the reason.
    assert "still moving" in note.inner_text()
    play.click()
    page.locator("#radio-card").wait_for(state="visible")
    assert page.locator("#radio-state").inner_text() == "Connecting…"
    page.click("#radio-stop")
    page.locator("#radio-preset").wait_for(state="visible")
    assert [c["action"] for c in calls] == ["play", "play", "stop"] and not writes
    assert "still moving" not in note.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
