"""A recorder command Core refused, passed on with Core's own code and message."""

from typing import Literal, NoReturn

from ..client.exceptions import HomeAssistantCommandError
from ..errors import ErrorCode
from .core_refusals import raise_core_refusal, refusal_code

_REJECTED_REQUEST_SUGGESTIONS = [
    "Correct the parameter named in Home Assistant's validation message",
    "With the HA-MCP component installed, include_schema=True on a read Core accepts shows the schema of the command that read uses",
]


def raise_recorder_refusal(
    kind: Literal["history", "statistics"],
    refusal: HomeAssistantCommandError,
    statistic_or_entity_ids: list[str],
) -> NoReturn:
    """Raise Core's refusal of a ``kind`` (history, statistics) request."""
    rejected = refusal_code(refusal) is ErrorCode.VALIDATION_INVALID_PARAMETER
    raise_core_refusal(
        f"Home Assistant refused the {kind} request",
        refusal,
        {"entity_ids": statistic_or_entity_ids},
        _REJECTED_REQUEST_SUGGESTIONS if rejected else None,
    )
