"""Focused Settings integration proof. APIs are intercepted: never a robot/host write."""

# ruff: noqa: F811
import json
import os
import time
from pathlib import Path

import pytest
from settings_ui_helpers import open_page
from test_assistant_modes_browser import ui  # noqa: F401

ROOT = Path(os.environ.get("SETTINGS_PROOF_DIR", ".artifacts/settings/final"))


@pytest.fixture
def settings_ui(ui):
    page, state, posts, errors = ui
    state["config"].update(
        language="en",
        continuous_conversation=False,
        motion_enabled=True,
        robot_tools_enabled=False,
        camera_enabled=False,
        camera_feed_enabled=False,
    )
    state["runtime"].update(motors_enabled=True, head_safely_folded=False, last_error="", robot_busy=False)
    state["badge"] = {"status": "idle", "running": False}
    state["agent_connection"] = {
        "state": "connected",
        "label": "Hermes",
        "fresh_for_ms": 25000,
        "detail": "Bridge available on the local network.",
    }
    page.route(
        "**/api/status",
        lambda r: r.fulfill(
            json={
                "config": state["config"],
                "runtime": state["runtime"],
                "agent_connection": state["agent_connection"],
            }
        ),
    )
    page.route(
        "**/api/updates",
        lambda r: r.fulfill(
            json={
                "supported": True,
                "current": {"version": "0.5.45"},
                "available": None,
                "checked_at": time.time(),
                "job": None,
                "history": [],
                "error": "",
            }
        ),
    )
    page.route(
        "**/api/models",
        lambda r: r.fulfill(json={"configured": True, "models": [{"id": "hermes-agent", "label": "Hermes default"}]}),
    )
    page.route("**/api/audio/volume", lambda r: r.fulfill(json={"volume": 35, "muted": False, "can_unmute": True}))

    def save(route):
        if route.request.method != "POST":
            route.fulfill(json={"ok": True, "config": state["config"]})
            return
        body = json.loads(route.request.post_data)
        posts.append(("/api/settings", body))
        state["config"].update(body)
        route.fulfill(json={"ok": True, "config": state["config"], "note": "Saved"})

    page.route("**/api/settings", save)
    posts.clear()
    errors.clear()
    page.reload()
    page.wait_for_function("!document.querySelector('main').hidden && typeof updateStatus==='function'")
    yield page, state, posts, errors


def test_original_settings_controls_are_single_and_form_owned(settings_ui):
    page, _, posts, errors = settings_ui
    before = json.loads(Path("tests/fixtures/settings-controls.json").read_text())
    actual = page.locator("input[id],select[id],textarea[id],button[id]").evaluate_all(
        "(xs)=>xs.filter(x=>x.id).map(x=>({id:x.id,tag:x.tagName,type:x.type,name:x.name,form:x.form?.id||null}))"
    )
    by_id = {item["id"]: item for item in actual}
    assert len(by_id) == len(actual), "duplicate settings controls"
    assert not [item["id"] for item in before if item["id"] not in by_id], "original functional controls lost"
    assert not [
        (item, by_id[item["id"]])
        for item in before
        if item["form"] == "settings-form" and by_id[item["id"]]["form"] != "settings-form"
    ], "moved fields lost form owner"
    assert not posts and not errors
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / "control-inventory.json").write_text(
        json.dumps(
            {
                "before": len(before),
                "global_controls_after": len(actual),
                "form_ownership_preserved": True,
                "original_ids_preserved": True,
            },
            indent=2,
        )
    )


def choose(page, key):
    """Open a Settings category from the list. Narrow windows go back to the list first."""
    item = page.locator(f'[data-settings-nav="{key}"]')
    if not item.is_visible():
        page.locator(".settings-back:visible").click()
        if not item.is_visible():  # that was a sub-page; one more step to the list
            page.locator(".settings-back:visible").click()
    item.click()
    assert page.locator("[data-settings-category]:visible").count() == 1
    assert page.locator(f'[data-settings-category="{key}"]').is_visible()


@pytest.mark.parametrize("width,theme", [(320, "light"), (390, "light"), (1440, "dark")])
def test_real_categories_are_separate_and_fit(settings_ui, width, theme):
    page, _, posts, errors = settings_ui
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(color_scheme=theme, reduced_motion="reduce")
    page.click("#tab-settings")
    ROOT.mkdir(parents=True, exist_ok=True)
    for key in ["everyday", "voice", "privacy", "accessories", "connections", "system"]:
        choose(page, key)
        page.wait_for_timeout(180)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), key
        assert page.locator("[data-settings-category]:visible").count() == 1
        assert page.locator(f'[data-settings-nav="{key}"]').get_attribute("aria-current") == "page"
        if width != 320 or key == "everyday":
            page.screenshot(path=str(ROOT / f"{key}-{width}-{theme}-top.png"), animations="disabled")
            page.screenshot(path=str(ROOT / f"{key}-{width}-{theme}-full.png"), full_page=True, animations="disabled")
    assert not posts, posts
    assert not errors, errors


def test_preferences_save_on_change_and_never_store_a_connection_draft(settings_ui):
    page, state, posts, errors = settings_ui
    page.click("#tab-settings")
    choose(page, "connections")
    page.fill("#bridge_url", "http://half-typed")
    choose(page, "voice")
    assert page.locator("#settings-save").is_hidden()
    page.select_option("#language", "nl")
    page.wait_for_function("document.getElementById('form-message').textContent === 'Saved'")
    choose(page, "everyday")
    page.check("#continuous_conversation")
    page.evaluate("settingsSaveQueue")
    assert posts == [("/api/settings", {"language": "nl"}), ("/api/settings", {"continuous_conversation": True})]
    choose(page, "connections")
    assert page.input_value("#bridge_url") == "http://half-typed", "draft lost on category change"
    page.fill("#bridge_url", "")
    page.click("#settings-save-button")
    assert page.evaluate("document.activeElement.id") == "bridge_url"
    assert len(posts) == 2, "invalid connection must not save"
    page.fill("#bridge_url", "http://hermes.test:9000")
    page.click("#settings-save-button")
    page.wait_for_function("document.getElementById('form-message').textContent === 'Connection saved'")
    body = posts[-1][1]
    assert body["bridge_url"] == "http://hermes.test:9000"
    assert not {"language", "camera_enabled", "robot_tools_enabled", "motion_enabled"} & set(body)
    assert not errors, errors


def test_rejected_preference_returns_to_the_saved_value(settings_ui):
    page, state, posts, errors = settings_ui
    page.click("#tab-settings")
    choose(page, "privacy")
    page.route("**/api/settings", lambda r: r.fulfill(status=423, json={"detail": "Kids Mode is active"}))
    page.locator("#camera_enabled").click()
    page.wait_for_function("document.getElementById('form-message').textContent.includes('Kids Mode is active')")
    assert not page.locator("#camera_enabled").is_checked(), "a refused permission must not look granted"
    assert not posts and not errors


def test_owner_chooses_where_one_time_looks_go(settings_ui):
    page, state, posts, errors = settings_ui
    state["config"].update(look_provider="openai", local_vision_enabled=False)
    page.reload()
    page.wait_for_function("!document.querySelector('main').hidden && typeof updateStatus==='function' && loaded")
    page.click("#tab-settings")
    choose(page, "privacy")
    assert page.input_value("#look_provider") == "openai" and page.locator("#look-provider-setup").is_hidden()
    page.select_option("#look_provider", "local")
    page.locator("#look-provider-setup button").wait_for()
    assert posts == [("/api/settings", {"look_provider": "local"})]
    ROOT.mkdir(parents=True, exist_ok=True)
    for width, height in ((390, 844), (1280, 900)):
        page.set_viewport_size({"width": width, "height": height})
        page.locator("#look_provider").scroll_into_view_if_needed()
        page.screenshot(path=ROOT / f"look-provider-{width}.png")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click("#look-provider-setup button")
    assert page.locator("#local_vision_enabled").is_visible() and not errors


def test_quick_changes_are_stored_in_order(settings_ui):
    page, state, posts, errors = settings_ui
    page.click("#tab-settings")
    choose(page, "privacy")
    held = []
    page.route("**/api/settings", lambda r: held.append(r))
    page.locator("#camera_enabled").click()
    page.locator("#camera_enabled").click()
    page.wait_for_timeout(150)
    assert len(held) == 1, "the second choice waits for the first"
    held[0].fulfill(status=500, json={"detail": "late failure"})
    page.wait_for_timeout(150)
    assert [json.loads(r.request.post_data) for r in held] == [{"camera_enabled": True}, {"camera_enabled": False}]
    held[1].fulfill(json={"ok": True, "config": {**state["config"], "camera_enabled": False}})
    page.evaluate("settingsSaveQueue")
    assert not page.locator("#camera_enabled").is_checked()
    assert not errors


def test_sub_pages_go_back_and_unsupported_accessories_stay_hidden(settings_ui):
    page, state, posts, errors = settings_ui
    page.click("#tab-settings")
    open_page(page, "mcp")
    assert page.locator('[data-settings-nav="connections"]').get_attribute("aria-current") == "page"
    page.locator("#settings-mcp .settings-back").click()
    assert page.locator("#settings-connections").is_visible()
    page.evaluate("renderHost({label: 'Mac', bluetooth_controller_supported: false, gpio_supported: false})")
    assert page.locator('[data-settings-nav="accessories"]').evaluate("e => e.closest('li').hidden")
    assert not posts and not errors


def test_real_connection_badge_and_permission_link_reveal_without_writes(settings_ui):
    page, state, posts, errors = settings_ui
    page.click("#tab-settings")
    choose(page, "system")
    page.locator("#agent-connection-badge").click()
    assert page.locator('[data-settings-category="connections"]').is_visible()
    assert page.locator("#agent-connection-details").is_visible()
    assert page.evaluate("document.activeElement.id") in ["agent-connection-details", "agent-connection-retry"]
    choose(page, "privacy")
    link = page.locator('[data-everyday-setting="camera_enabled"]')
    link.click()
    assert page.locator("#camera_enabled").is_visible()
    assert page.evaluate("document.activeElement.id") == "camera_enabled"
    assert not page.locator("#camera_enabled").is_checked()
    page.reload()
    page.wait_for_function("!document.querySelector('main').hidden")
    assert page.locator('[data-settings-category="privacy"]').is_visible()  # the address keeps the page
    assert not posts, posts
    assert not errors, errors


@pytest.mark.parametrize("width", [390, 1440])
def test_settings_is_a_list_then_a_page_and_back_returns(settings_ui, width):
    page, _, posts, errors = settings_ui
    page.set_viewport_size({"width": width, "height": 844})
    page.click("#tab-settings")
    wide = width >= 840
    assert page.locator("[data-settings-nav]:visible").count() == 6
    assert page.locator("[data-settings-category]:visible").count() == (1 if wide else 0)
    page.click('[data-settings-nav="voice"]')
    assert page.locator("#settings-voice").is_visible()
    assert page.evaluate("location.hash") == "#settings/voice"
    assert (page.locator("[data-settings-nav]:visible").count() == 6) == wide
    page.go_back()
    assert page.evaluate("location.hash") == "#settings"
    assert page.locator("[data-settings-nav]:visible").count() == 6
    assert page.locator("#settings-voice").is_visible() == wide
    assert not posts and not errors


def test_failed_save_is_still_visible_on_the_settings_list(settings_ui):
    page, _, posts, errors = settings_ui
    page.set_viewport_size({"width": 390, "height": 844})
    page.click("#tab-settings")
    choose(page, "privacy")
    page.locator(".settings-back:visible").click()
    page.evaluate("document.getElementById('form-message').textContent = 'Not saved'")
    assert page.locator("#form-message").is_visible()
    assert page.locator("[data-settings-category]:visible").count() == 0
    assert not posts and not errors
