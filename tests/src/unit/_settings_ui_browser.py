"""The served settings page in real Chromium."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from starlette.requests import Request

from ha_mcp.settings_ui import render_settings_html

from ._js_harness import missing_dep

if TYPE_CHECKING:
    from playwright.sync_api import Page


@contextmanager
def served_page(
    language: str, width: int, height: int, **context: Any
) -> Iterator[Page]:
    """The served page, script included, in Chromium."""
    page = render_settings_html(
        Request(
            {
                "type": "http",
                "headers": [],
                "query_string": f"ha_lang={language}".encode(),
            }
        )
    )
    url = "http://settings.test/mcp/settings"
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        missing_dep("playwright not installed — run `uv sync --group dev`")
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(args=["--no-sandbox"])
        except Error as error:
            missing_dep(
                "Chromium did not start — run `uv run playwright install "
                f"chromium` to enable the viewport tests\n{error}"
            )
        with browser:
            document = browser.new_page(
                viewport={"width": width, "height": height}, **context
            )
            document.route(
                "**/*",
                lambda route: (
                    route.fulfill(body=page, content_type="text/html")
                    if route.request.url == url
                    else route.abort()
                ),
            )
            document.goto(url)
            yield document
