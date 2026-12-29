"""The live-view movement controls must fit inside the picture at every layout. No camera or robot."""

# ruff: noqa: F811
import pytest
from test_assistant_modes_browser import ui  # noqa: F401

CONTROLS = ["#camera-control-stop", "#camera-joystick", "#camera-control-center", "#camera-control-speed"]


@pytest.mark.parametrize("width", [360, 412, 700, 899, 900, 1024, 1280, 1440])
def test_live_movement_controls_are_unclipped_and_apart(ui, width):
    page, _state, posts, errors = ui
    page.set_viewport_size({"width": width, "height": 850})
    page.evaluate("activateTab('robot')")
    page.evaluate("""() => {
      document.querySelector('#camera-viewer').classList.add('live');
      document.querySelector('#camera-control-overlay').hidden = false;
    }""")
    view = page.locator("#camera-viewer").bounding_box()
    boxes = [page.locator(selector).bounding_box() for selector in CONTROLS]
    for selector, box in zip(CONTROLS, boxes, strict=True):
        assert box["x"] >= view["x"] and box["x"] + box["width"] <= view["x"] + view["width"], selector
        assert box["y"] >= view["y"] and box["y"] + box["height"] <= view["y"] + view["height"], selector
    for upper, lower in zip(boxes, boxes[1:], strict=False):
        assert upper["y"] + upper["height"] <= lower["y"], "controls overlap"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not posts and not errors
