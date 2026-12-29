"""Rendered Settings spacing, with all device/API traffic intercepted."""

# ruff: noqa: F811
import pytest
from settings_ui_helpers import choose, open_page
from test_settings_navigation_browser import settings_ui, ui  # noqa: F401


@pytest.mark.parametrize("width,height,theme", [(390, 760, "dark"), (320, 760, "light"), (1440, 900, "dark")])
def test_settings_rows_save_and_stop_are_tappable(settings_ui, width, height, theme):
    page, _, posts, errors = settings_ui
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
    page.click("#tab-settings")
    hit = """e => {
      e.scrollIntoView({block: 'center'});
      const b = e.getBoundingClientRect(), t = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
      return b.height >= 47.999 && (t === e || e.contains(t));
    }"""
    for key in ("everyday", "voice", "connections", "system"):
        choose(page, key)
        rows = page.locator(f"#settings-{key} .settings-row")
        assert rows.count() >= 1
        assert all(rows.nth(i).evaluate(hit) for i in range(rows.count())), key
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), key
    choose(page, "connections")
    save = page.locator("#settings-save-button")
    assert save.evaluate(hit)
    # Save belongs to the connection fields above it, not to the rows that follow.
    assert save.bounding_box()["y"] < page.locator("#settings-connections .settings-rows").bounding_box()["y"]
    open_page(page, "diagnostics")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.evaluate("""updateStatus({runtime: {power_mode: 'awake', motors_enabled: true, state: 'speaking',
      kids_mode: {}}})""")
    route = page.locator(".global-robot-status .voice-route")
    assert route.evaluate("(e)=>getComputedStyle(e).borderTopWidth") == "0px"
    assert page.locator("#voice-stop-button").evaluate(hit)
    assert not posts and not errors
