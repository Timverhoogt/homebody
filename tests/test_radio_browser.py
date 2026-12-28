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
            if args["action"] == "stop":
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
    page.click("#radio-up")
    page.wait_for_function("document.getElementById('radio-level').textContent.includes('67%')")
    assert writes == [{"volume": 67}] and calls == ["gentle"]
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
    assert held and calls == ["gentle", "groovy", "stop"] and not errors
    held[0].fulfill(json={**state, "active": True, "mode": "groovy"})
    assert card.is_hidden()
