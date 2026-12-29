# ruff: noqa: F811 -- imported fixture is intentionally a test parameter
"""Mocked Chromium: family guidance agrees with automatic first-turn listening."""

from pathlib import Path

import pytest
from test_assistant_modes_browser import ui  # noqa: F401


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_kids_start_guidance_matches_first_listen(ui, width):
    page, state, posts, errors = ui
    page.set_viewport_size({"width": width, "height": 900})
    page.click("#tab-kids")
    note = page.locator(".kids-host-note")
    note.scroll_into_view_if_needed()
    text = note.inner_text()
    assert "Just answer Reachy" in text  # no wake phrase for the first answer
    assert "After a pause, say “Hey Reachy”" in text and "“stop”" in text
    grownup = page.locator("#kids-grownup-note").inner_text()
    assert "Stay nearby" in grownup and "AI providers" in grownup
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    destination = Path(__file__).resolve().parents[1] / ".artifacts" / "kids-guidance"
    destination.mkdir(parents=True, exist_ok=True)
    note.screenshot(path=str(destination / f"guide-{width}.png"))
    assert not errors
