"""How ha_search reads its list and timeout parameters."""

from ...client.websocket_client import DEFAULT_COMMAND_WAIT_TIMEOUT
from ...errors import create_validation_error
from ..coercion import parse_string_list_param
from ..helpers import raise_tool_error

# Seconds; the margin is for the component's work besides the frontend's code.
_SEARCH_TIMEOUT = 20
_REPLY_MARGIN = 10


def _search_list(
    value: str | list[str] | None, parameter: str, *, is_filter: bool = False
) -> list[str] | None:
    """Parse a list parameter (CSV accepted except for ``search_types``) and
    attach validation errors to it."""
    try:
        parsed = parse_string_list_param(
            value, parameter, allow_csv=parameter != "search_types"
        )
        # An empty string is no filter. An empty list is a filter that names
        # nothing: passed over, the search would answer as if it were not there.
        if is_filter and parsed == [] and value != "":
            raise ValueError(f"{parameter} must name at least one value")
    except ValueError as exc:
        raise_tool_error(create_validation_error(str(exc), parameter=parameter))
    return parsed


def _reply_wait(search_timeout: int, reply_timeout: int | None) -> float:
    """How long to wait for the component's answer to a search."""
    if reply_timeout is None:
        return max(DEFAULT_COMMAND_WAIT_TIMEOUT, search_timeout + _REPLY_MARGIN)
    if reply_timeout <= search_timeout:
        raise_tool_error(
            create_validation_error(
                "reply_timeout must be longer than search_timeout.",
                parameter="reply_timeout",
            )
        )
    return reply_timeout
