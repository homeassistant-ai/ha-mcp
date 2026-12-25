"""The settings searches in real Chromium; without it these tests skip, in CI they fail."""

from __future__ import annotations

import itertools

import pytest

from ._settings_ui_browser import served_page


def test_a_locked_editor_a_search_finds_reads_from_top_to_bottom_on_a_phone() -> None:
    """The name keeps the whole line; beside the note it broke after each letter."""
    off = {"value": False, "type": "bool", "origin": "default", "editable": True}
    flags = {"enable_beta_features": off, "enable_filesystem_tools": off}
    with served_page("en", 320, 800, has_touch=True) as phone:
        phone.route(
            "**/api/settings/features",
            lambda route: route.fulfill(json={"flags": flags}),
        )
        phone.reload()
        phone.locator("#tab-server").click()
        phone.locator("#serverSearch").fill("sensor.yaml")

        row = phone.locator(".fs-custom-paths-sub")
        row.locator("#fsCustomPathsLock").wait_for()
        boxes = [
            row.locator(part).first.bounding_box()
            for part in (".feature-name", "#fsCustomPathsLock", ".feature-help")
        ]

    for above, below in itertools.pairwise(boxes):
        assert above is not None
        assert below is not None
        assert below["y"] >= above["y"] + above["height"]


@pytest.mark.parametrize(("width", "touch"), [(320, True), (1600, False)])
@pytest.mark.parametrize(
    ("tab", "field"), [("tools", "#search"), ("server", "#serverSearch")]
)
def test_typing_scrolls_only_a_search_out_of_view(
    tab: str, field: str, width: int, touch: bool
) -> None:
    tools = [
        {"name": f"ha_entity_{n}", "title": f"Entity {n}", "primary_tag": "Search"}
        for n in range(20)
    ]
    with served_page("en", width, 400, has_touch=touch) as document:
        document.route(
            "**/api/settings/tools",
            lambda route: route.fulfill(json={"tools": tools, "states": {}}),
        )
        document.reload()
        document.locator(".group-name").wait_for(state="attached")
        document.locator(f"#tab-{tab}").click()
        search = document.locator(field)
        search.evaluate(
            "(input) => { input.focus(); input.scrollIntoView({block: 'end'}); }"
        )
        in_view = search.bounding_box()
        document.keyboard.press("e")
        assert search.bounding_box() == in_view, "typing moved a visible search"
        document.evaluate("""() => document.querySelectorAll('html, .content')
            .forEach((area) => { area.scrollTop = area.scrollHeight; })""")
        before = search.bounding_box()
        document.keyboard.press("n")
        after = search.bounding_box()
        tabs = document.locator(".tabs").bounding_box()

    assert before is not None
    assert after is not None
    assert tabs is not None
    assert before["y"] < 0, "the search was still in view"
    assert after["y"] >= tabs["y"] + tabs["height"]
