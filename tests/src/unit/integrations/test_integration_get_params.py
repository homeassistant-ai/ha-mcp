"""A parameter ``ha_get_integration`` does not use in a call is named in a
warning, never dropped in silence.

The calls through the tool itself: test_tools_integrations_get.py,
test_flow_catalog_core.py.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from ha_mcp.tools.integration_get_params import given_params, warn_unused
from ha_mcp.tools.tools_integrations import IntegrationTools


def _ignored(mode: str, given: dict[str, Any]) -> list[str]:
    """What a ``mode`` call that set ``given`` is told was ignored."""
    response: dict[str, Any] = {}
    warn_unused(response, mode, given)
    return [
        name
        for warning in response.get("warnings", [])
        for name in warning.partition(" ignored: ")[0].split(", ")
    ]


def test_every_parameter_of_the_tool_is_used_by_one_of_its_modes() -> None:
    """A new parameter left out of the table would be reported as ignored
    while the tool uses it."""
    names = inspect.signature(IntegrationTools(None).ha_get_integration).parameters

    unused = [
        name
        for name in names
        if all(
            name in _ignored(mode, {"include_diagnostics": True, name: 1})
            for mode in ("catalog", "list", "entry")
        )
    ]

    assert names
    assert unused == []


def test_only_arguments_that_differ_from_their_defaults_are_given() -> None:
    def tool(*, limit: int = 50, query: str | None = None, deep: bool = False) -> None:
        """Takes three optional parameters."""

    values = {"limit": None, "query": "hue", "deep": False, "local": 1}

    assert given_params(tool, values) == {"query": "hue"}
    assert given_params(tool, {**values, "limit": 50}) == {"query": "hue"}


@pytest.mark.parametrize(
    ("mode", "used", "ignored"),
    [
        (
            "catalog",
            {"catalog": True, "query": "hue", "category": "helpers", "offset": 3},
            {"domain": "hue", "limit": 5, "entry_id": "x"},
        ),
        (
            "list",
            {
                "query": "hue",
                "exact_match": False,
                "limit": 5,
                "offset": 3,
                "domain": "hue",
                "integration_type": "hub",
                "include_options": True,
                "include_flows": True,
            },
            {"include_health": True, "include_subentries": True, "device_id": "d"},
        ),
        (
            "entry",
            {
                "entry_id": "x",
                "include_options": True,
                "include_flows": True,
                "include_subentries": True,
                "include_ws_commands": True,
                "include_related": True,
                "include_health": True,
                "include_diagnostics": True,
                "device_id": "d",
                "diagnostics_data_limit": 5,
            },
            {"domain": "hue", "query": "hue", "limit": 5},
        ),
    ],
    ids=["catalog", "list", "entry"],
)
def test_a_mode_names_the_parameters_it_does_not_use_and_no_other(
    mode: str, used: dict[str, Any], ignored: dict[str, Any]
) -> None:
    assert _ignored(mode, used) == []
    assert _ignored(mode, {**used, **ignored}) == list(ignored)


def test_diagnostics_parameters_without_the_dump_are_named() -> None:
    assert _ignored("entry", {"entry_id": "x", "device_id": "d"}) == ["device_id"]


def test_the_warnings_a_response_already_has_are_kept() -> None:
    response: dict[str, Any] = {"warnings": ["log levels unavailable"]}

    warn_unused(response, "entry", {"query": "hue"})

    assert response["warnings"][0] == "log levels unavailable"
    assert len(response["warnings"]) == 2
