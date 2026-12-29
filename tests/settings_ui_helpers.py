"""Use the real responsive Settings navigation in browser checks."""


def choose(page, key):
    page.locator("#panel-settings").wait_for(state="visible")
    picker = page.locator("#settings-category-select")
    if picker.is_visible():
        picker.select_option(key)
    else:
        page.locator(f'[data-settings-nav="{key}"]').click()
    assert page.locator("[data-settings-category]:visible").count() == 1
    assert page.locator(f'[data-settings-category="{key}"]').is_visible()


def open_page(page, key):
    """Tap the row that leads to a Settings sub-page, starting from its parent category."""
    parent = page.locator(f'[data-settings-category="{key}"]').get_attribute("data-settings-parent")
    choose(page, parent)
    page.locator(f'[data-settings-category="{parent}"] [data-settings-open="{key}"]').click()
    assert page.locator("[data-settings-category]:visible").count() == 1
    assert page.locator(f'[data-settings-category="{key}"]').is_visible()
