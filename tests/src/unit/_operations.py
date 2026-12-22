"""Keep the device operation store empty between tests: an autouse fixture
for the modules that import it."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from ha_mcp.utils.operation_manager import get_operation_manager


@pytest.fixture(autouse=True)
def operations_without_listener() -> Iterator[None]:
    """Operations start and end empty."""
    get_operation_manager().operations.clear()
    yield
    get_operation_manager().operations.clear()
