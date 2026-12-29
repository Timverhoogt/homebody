"""Live view on the dashboard: honest state, one-tap stop, never an automatic start. Synthetic backend."""

import os
from pathlib import Path

import pytest
from test_speaker_volume_browser import browser_page, wait_ready  # noqa: F401


@pytest.mark.parametrize("width", [390, 1440])
def test_live_view_start_banner_stop_and_kids(browser_page, tmp_path, width):  # noqa: F811
    page, _, writes, _ = browser_page
    page.set_default_timeout(6000)
    page.set_viewport_size({"width": width, "height": 910})
    page.emulate_media(color_scheme="dark" if width == 1440 else "light")
    wait_ready(page)
    calls, errors = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    view = {"active": False, "starting": False, "seconds_remaining": 0, "blocked_reason": ""}
    runtime = {"state": "waiting_for_wake_word", "power_mode": "awake", "agent": {"profile": "conversation"},
               "live_view": view}
    page.route("**/api/status", lambda route: route.fulfill(json={
        "config": {"capability_profile": "conversation"}, "runtime": runtime}))

    def api(route):
        action = route.request.url.rsplit("/", 1)[-1]
        calls.append(action)
        assert route.request.headers["x-homebody-csrf"] == "fixture"
        if action == "start" and len(calls) == 1:
            return route.fulfill(status=409, json={"detail": "Audio output is busy; try again shortly"})
        view.update(active=action == "start", seconds_remaining=599 if action == "start" else 0)
        route.fulfill(json={"ok": True})

    page.route("**/api/live-view/*", api)
    page.evaluate("document.getElementById('tab-dashboard').click()")
    start, card, stop = page.locator("#everyday-live-view"), page.locator("#live-view-card"), page.locator(
        "#live-view-stop")
    start.wait_for()
    assert not calls and card.is_hidden()
    fits = """() => [...document.querySelectorAll('.everyday-actions button:not([hidden])')]
        .every(b => b.scrollWidth <= b.clientWidth + 1)"""
    assert page.evaluate(fits)
    page.wait_for_timeout(500)  # entrance animation, for a readable screenshot
    shots = os.getenv("HOMEBODY_TEST_SCREENSHOTS")
    folder = tmp_path if shots in (None, "", "0", "1") else Path(shots)
    folder.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(folder / f"live-view-idle-{width}.png"))
    start.click()
    page.wait_for_function("document.getElementById('live-view-note').textContent.includes('busy')")
    page.wait_for_function("document.getElementById('live-view-title').textContent === 'Reachy is not watching'")
    start.wait_for()
    start.click()
    page.wait_for_function("document.getElementById('live-view-title').textContent === 'Reachy is watching live'")
    assert "9:59" in card.inner_text() and "OpenAI" in card.inner_text() and start.is_hidden()
    assert page.evaluate(fits)
    assert stop.bounding_box()["height"] >= 48
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=str(folder / f"live-view-on-{width}.png"))
    stop.click()
    card.wait_for(state="hidden")
    assert calls == ["start", "start", "stop"] and not writes and not errors
    view["active"] = True
    card.wait_for()
    runtime["kids_mode"] = {"locked": True}
    card.wait_for(state="hidden")
    assert start.is_hidden() and not errors
