"""Use the real responsive Settings navigation in browser checks."""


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


def open_page(page, key):
    """Tap the row that leads to a Settings sub-page, starting from its parent category."""
    parent = page.locator(f'[data-settings-category="{key}"]').get_attribute("data-settings-parent")
    choose(page, parent)
    page.locator(f'[data-settings-category="{parent}"] [data-settings-open="{key}"]').click()
    assert page.locator("[data-settings-category]:visible").count() == 1
    assert page.locator(f'[data-settings-category="{key}"]').is_visible()
