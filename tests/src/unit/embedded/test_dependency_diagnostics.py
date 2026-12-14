"""Unit tests for naming the real import error behind a start failure (issue #2239).

The incident: fastmcp caught ``ImportError: cannot import name 'Icon' from
'mcp.types'`` and re-raised its generic "FastMCP server support is not
installed" hint, which names the one thing that is not wrong.
"""

from __future__ import annotations

from custom_components.ha_mcp_tools.dependency_diagnostics import (
    describe_dependency_failure,
    root_import_failure,
)

_FASTMCP_HINT = (
    "FastMCP server support is not installed. "
    "Install `fastmcp` or `fastmcp-slim[server]`."
)
_ICON_IMPORT_ERROR = "cannot import name 'Icon' from 'mcp.types'"


class TestRootImportFailure:
    def test_returns_the_cause_behind_the_fastmcp_hint(self):
        """Regression for the reported incident's exception shape."""
        try:
            try:
                raise ImportError(_ICON_IMPORT_ERROR)
            except ImportError as cause:
                raise ImportError(_FASTMCP_HINT) from cause
        except ImportError as outer:
            hint = outer

        assert root_import_failure(hint) is hint.__cause__
        assert str(root_import_failure(hint)) == _ICON_IMPORT_ERROR

    def test_returns_the_deepest_import_error_not_the_first(self):
        try:
            try:
                try:
                    raise ImportError("deepest")
                except ImportError as innermost:
                    raise ImportError("middle") from innermost
            except ImportError as middle:
                raise ImportError("outermost") from middle
        except ImportError as outer:
            hint = outer

        assert str(root_import_failure(hint)) == "deepest"

    def test_follows_context_when_there_is_no_cause(self):
        try:
            try:
                raise ImportError(_ICON_IMPORT_ERROR)
            except ImportError:
                # The missing ``from`` IS the scenario: only __context__ links.
                raise RuntimeError("wrapped without from")  # noqa: B904
        except RuntimeError as outer:
            wrapper = outer

        assert wrapper.__cause__ is None
        assert root_import_failure(wrapper) is wrapper.__context__

    def test_suppressed_context_is_not_followed(self):
        try:
            try:
                raise ImportError(_ICON_IMPORT_ERROR)
            except ImportError:
                raise RuntimeError("deliberately detached") from None
        except RuntimeError as outer:
            wrapper = outer

        assert root_import_failure(wrapper) is wrapper

    def test_chain_without_an_import_error_returns_the_exception(self):
        try:
            try:
                raise ValueError("inner")
            except ValueError as cause:
                raise RuntimeError("outer") from cause
        except RuntimeError as outer:
            wrapper = outer

        assert root_import_failure(wrapper) is wrapper

    def test_cyclic_chain_terminates(self):
        first = ImportError("first")
        second = ImportError("second")
        first.__cause__ = second
        second.__cause__ = first

        assert root_import_failure(first) is second


class TestDescribeDependencyFailure:
    def test_names_the_failed_import_and_asks_for_a_restart(self):
        message = describe_dependency_failure(ImportError(_ICON_IMPORT_ERROR))
        assert _ICON_IMPORT_ERROR in message
        assert "Restart Home Assistant" in message
        assert "redownload" not in message.lower()

    def test_message_less_exception_still_names_its_type(self):
        assert "ImportError" in describe_dependency_failure(ImportError())
