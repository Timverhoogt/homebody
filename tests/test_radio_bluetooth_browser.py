"""Speaker selection in Chromium, with no system or device access."""

import os
from pathlib import Path

import pytest
from test_speaker_volume_browser import browser_page, wait_ready  # noqa: F401


@pytest.mark.parametrize("width", [390, 1440])
def test_radio_output_choice_and_stop(browser_page, tmp_path, width):  # noqa: F811
    page, _, writes, _ = browser_page
    page.set_default_timeout(5000)
    page.set_viewport_size({"width": width, "height": 910})
    page.emulate_media(color_scheme="dark" if width == 1440 else "light")
    wait_ready(page)
    calls, errors, held = [], [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    state = {"active": False, "default_station": "lofi"}
    token = "c" * 32
    runtime = {"state": "waiting_for_wake_word", "power_mode": "awake", "agent": {"profile": "conversation"}}
    page.route("**/api/status", lambda route: route.fulfill(json={
        "config": {"capability_profile": "conversation"}, "runtime": runtime,
    }))

    def api(route):
        output = route.request.url.endswith("/output")
        volume = route.request.url.endswith("/volume")
        if route.request.method == "POST":
            args = route.request.post_data_json
            calls.append(args)
            assert route.request.headers["x-homebody-csrf"] == "fixture"
            if output:
                state.update(speaker="KEF EGG", output_id=token, bluetooth_volume=50)
            elif volume:
                if args["volume"] == 5:
                    held.append(route)
                    return
                state["bluetooth_volume"] = args["volume"]
            else:
                state["active"] = False
        elif output:
            return route.fulfill(json={"speakers": [{"id": token, "name": "KEF EGG"}]})
        route.fulfill(json=state)

    page.route("**/api/audio/radio**", api)
    page.evaluate("document.getElementById('tab-dashboard').click()")
    preset, card = page.locator("#radio-preset"), page.locator("#radio-card")
    preset.wait_for()
    assert not calls
    page.locator("#radio-output").click()
    options = page.locator("#radio-options")
    kef = options.get_by_role("button", name="KEF EGG")
    kef.wait_for()
    destination = os.getenv("HOMEBODY_TEST_SCREENSHOTS")
    shots = tmp_path if destination in (None, "", "0", "1") else Path(destination)
    shots.mkdir(parents=True, exist_ok=True)
    preset.screenshot(path=str(shots / f"speakers-{width}.png"))
    assert kef.bounding_box()["height"] >= 48
    kef.click()
    page.wait_for_function("document.getElementById('radio-output').textContent.includes('KEF EGG')")
    assert calls == [{"output": token}] and not writes and options.is_hidden()
    preset.locator("#radio-bt-down").click()
    page.wait_for_function("document.getElementById('radio-bt-level').textContent === '45%'")
    assert calls[-1] == {"session": "", "volume": 45, "output": token}
    state.update(active=True, session="b" * 32, station_id="lofi", mode="still", can_move=False,
                 state="playing", player_enqueued=True, paused_for_voice=False)
    card.wait_for()
    assert "KEF EGG" in card.inner_text() and page.locator("#radio-up").is_hidden()
    assert page.locator("#radio-movement").is_hidden()
    card.locator("#radio-bt-up").click()
    page.wait_for_function("document.getElementById('radio-bt-level').textContent === '50%'")
    assert calls[-1] == {"session": state["session"], "volume": 50, "output": token}
    card.locator("#radio-bt-range").press("Home")
    page.wait_for_function("document.getElementById('radio-bt-level').textContent === '0%'")
    assert calls[-1] == {"session": state["session"], "volume": 0, "output": token}
    assert card.locator("#radio-bt-down").is_disabled() and not writes
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    card.screenshot(path=str(shots / f"bluetooth-{width}.png"))
    card.locator("#radio-bt-up").click()
    page.wait_for_function("document.getElementById('radio-bt-up').disabled")
    assert held and not card.locator("#radio-stop").is_disabled()
    page.locator("#radio-stop").click()
    preset.wait_for()
    assert calls[-1] == {"session": state["session"], "action": "stop"} and not errors
    held[0].fulfill(json={**state, "active": True, "bluetooth_volume": 5})
    assert card.is_hidden() and not writes and not errors
    runtime["kids_mode"] = {"locked": True}
    preset.wait_for(state="hidden")
    assert "KEF EGG" not in preset.text_content() + card.text_content()
