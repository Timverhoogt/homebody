"""docs/design-system.md, measured on the rendered pages. Fixture data only."""

# ruff: noqa: F811
import pytest
from test_assistant_modes_browser import ui  # noqa: F401

PAGES = ["dashboard", "agent", "kids", "announce", "robot"]
SETTINGS = ["everyday", "voice", "privacy", "accessories", "connections", "system", "suggestions", "voice-advanced",
            "agent-setup", "local-vision", "mcp", "home-assistant", "household-tools", "diagnostics"]
MEASURE = """() => {
  const seen = e => { const r = e.getBoundingClientRect(); return r.width > 1 && r.height > 1
    && getComputedStyle(e).visibility !== 'hidden' && !e.closest('.sr-only'); };
  const name = e => e.id || e.className?.baseVal || e.className || e.tagName;
  const controls = [...document.querySelectorAll('main :is(button, select, summary, a.button)')].filter(seen)
    .filter(e => { const r = e.getBoundingClientRect(); return r.height < 47.5 || r.width < 44; }).map(name);
  const tiny = [...document.querySelectorAll('main *')].filter(e => seen(e) && !e.closest('svg, pre, .robot-power dt')
    && [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())
    && parseFloat(getComputedStyle(e).fontSize) < 11.9).map(name);
  return {controls, tiny, overflow: document.documentElement.scrollWidth - innerWidth};
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [360, 412, 700, 840, 1280])
def test_targets_type_and_width_on_every_page(ui, width, scheme):
    page, _, posts, errors = ui
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    for tab in PAGES:
        page.evaluate("t => activateTab(t)", tab)
        assert page.evaluate(MEASURE) == {"controls": [], "tiny": [], "overflow": 0}, tab
    page.evaluate("activateTab('settings')")
    for key in SETTINGS:
        page.evaluate("k => HomebodySettings.select(k)", key)
        assert page.evaluate(MEASURE) == {"controls": [], "tiny": [], "overflow": 0}, key
    assert not posts and not errors


@pytest.mark.parametrize("width", [390, 700, 1280])
def test_navigation_is_a_bar_then_a_rail_and_nothing_covers_the_header(ui, width):
    page, _, _, errors = ui
    page.set_viewport_size({"width": width, "height": 844})
    for tab in [*PAGES, "settings"]:
        page.evaluate("t => activateTab(t)", tab)
        for control in ("#tab-dashboard", "#tab-robot", "#tab-settings", "#agent-connection-badge"):
            uncovered = page.locator(control).evaluate("""e => { const r = e.getBoundingClientRect();
              return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); }""")
            assert uncovered, (tab, control)
    nav = page.locator(".tabs-primary").bounding_box()
    assert (nav["width"] > nav["height"]) == (width < 600)
    assert not errors


@pytest.mark.parametrize("width", [390, 1280])
def test_stop_speaking_floats_only_during_a_turn(ui, width):
    page, _, posts, errors = ui
    page.set_viewport_size({"width": width, "height": 844})
    page.evaluate("activateTab('robot')")
    show = "s => updateStatus({runtime: {power_mode: 'awake', motors_enabled: true, state: s, kids_mode: {}}})"
    page.evaluate(show, "waiting_for_wake_word")
    assert page.locator("#voice-stop-button").is_hidden()
    page.evaluate(show, "speaking")
    page.evaluate("activateTab('settings'); activateTab('robot')")  # reachable from the first frame of a page
    stop = page.locator("#voice-stop-button")
    assert stop.is_visible() and page.locator("#voice-now").inner_text() == "Speaking…"
    box = stop.bounding_box()
    nav = page.locator(".tabs-primary").bounding_box()
    assert box["height"] >= 48 and box["y"] + box["height"] <= 844
    if width < 600:
        assert box["y"] + box["height"] <= nav["y"]
    assert stop.evaluate("""e => { const r = e.getBoundingClientRect();
      return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); }""")
    assert not posts and not errors
