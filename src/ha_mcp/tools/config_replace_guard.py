"""Require a prior read before a full config replaces an existing item.

A ``config`` write to a dashboard, automation, script or scene that already
exists must carry the ``config_hash`` from the caller's read, or set
``force_replace=True`` to overwrite deliberately. Without either, a client
replaying a stale copy would silently undo changes made since it read.
"""

from typing import Annotated

from pydantic import Field

from ..errors import ErrorCode, create_error_response
from .helpers import raise_tool_error

ForceReplaceParam = Annotated[
    bool,
    Field(
        default=False,
        description=(
            "Replace an existing item with config without config_hash. "
            "Changes made since your last read are lost; use only for a "
            "deliberate overwrite."
        ),
    ),
]


def reject_force_without_config(force_replace: bool, has_config: bool) -> None:
    """Refuse force_replace outside a full config replacement."""
    if force_replace and not has_config:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "force_replace applies only to a full config replacement",
                suggestions=["Pass config with force_replace, or omit force_replace"],
                context={"parameter": "force_replace"},
            )
        )


def require_replace_hash(
    kind: str,
    identifier: str,
    get_tool: str,
    edit_modes: str,
    *,
    config_hash: str | None,
    force_replace: bool,
) -> None:
    """Refuse a hashless full replacement of an existing item unless forced."""
    if config_hash is not None or force_replace:
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"{kind.capitalize()} {identifier!r} already exists. Replacing it "
            "with config requires its current config_hash. Nothing was written.",
            suggestions=[
                f"Call {get_tool}, then resubmit with its config_hash",
                f"For a targeted edit, use {edit_modes} instead of resending the whole config",
                "Set force_replace=true only to overwrite it deliberately",
            ],
            context={
                "identifier": identifier,
                "parameter": "config_hash",
                "write_committed": False,
            },
        )
    )
