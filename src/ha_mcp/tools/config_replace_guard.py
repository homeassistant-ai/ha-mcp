"""Require a prior read before a full config replaces an existing item.

A ``config`` write over a dashboard's saved config, or over an existing
automation, script or scene, must carry the ``config_hash`` from the caller's
read, or set ``force_replace=True`` to overwrite deliberately. Without either,
a client replaying a stale copy would silently undo changes made since it read.
"""

from typing import Annotated, Any

from pydantic import Field

from ..errors import ErrorCode, create_error_response, create_validation_error
from .helpers import raise_tool_error

ForceReplaceParam = Annotated[
    bool,
    Field(
        default=False,
        description=(
            "Replace an existing item with config without config_hash. "
            "Changes made since your last read are lost; use only for a "
            "deliberate overwrite. A config_hash passed with it is still checked."
        ),
    ),
]


def reject_force_without_config(*, force_replace: bool, has_config: bool) -> None:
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


def reject_second_copy(
    config: dict[str, Any],
    entity_id: str | None,
    config_hash: str | None,
    *,
    force_replace: bool,
) -> None:
    """Refuse to create an automation with what belongs to an existing one.

    Without an entity_id the write creates, whatever the rest of the call says
    about the automation it was read from.
    """
    if entity_id is not None:
        return
    if "id" in config:
        existing_id = config["id"]
        raise_tool_error(
            create_validation_error(
                f"Config contains 'id' field ('{existing_id}') but no entity_id was provided. "
                "This would create a duplicate automation instead of updating the existing one.",
                parameter="entity_id",
                details=f"To update, pass entity_id='{existing_id}' (or the automation's entity_id). "
                "To create a genuinely new automation, remove the 'id' field from the config.",
            )
        )
    replaces = {"config_hash": config_hash, "force_replace": force_replace}
    if given := " and ".join(name for name, value in replaces.items() if value):
        raise_tool_error(
            create_validation_error(
                f"{given} given without an entity_id. This would create a second "
                "automation beside the one to replace.",
                parameter="entity_id",
                details="To replace an automation, pass its entity_id. "
                f"To create a new one, leave out {given}.",
            )
        )


def replace_hash_problems(
    kind: str,
    id_key: str,
    identifier: str,
    *,
    read: str,
    edit_modes: str,
    force_replace: bool,
    detail: str = "",
    create_instead: str = "",
) -> list[dict[str, Any]]:
    """The refusal of a hashless replacement of an existing item, if unforced.

    Callers ask only when no ``config_hash`` was supplied. ``read`` names the
    call that returns the full config with its hash, and ``id_key`` the
    tool's own identifier parameter. ``detail`` describes what is stored, and
    ``create_instead`` says how to create a separate item when the caller may
    have reused an id by mistake.
    """
    if force_replace:
        return []
    return [
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"{kind.capitalize()} {identifier!r} already exists. {detail}"
            "Replacing it with config requires its current config_hash. "
            "Nothing was written.",
            suggestions=[
                *([create_instead] if create_instead else []),
                (
                    f"Read the full config with {read}, apply your change to that "
                    "config, and submit it with its config_hash"
                ),
                f"For a targeted edit, use {edit_modes} instead of resending the whole config",
                "Set force_replace=true only to overwrite it deliberately",
            ],
            context={
                id_key: identifier,
                "action": "set",
                "parameter": "config_hash",
                "write_committed": False,
            },
        )
    ]


def require_replace_hash(
    kind: str,
    id_key: str,
    identifier: str,
    *,
    read: str,
    edit_modes: str,
    force_replace: bool,
    detail: str = "",
    create_instead: str = "",
) -> None:
    """Raise :func:`replace_hash_problems`' refusal, if there is one."""
    for problem in replace_hash_problems(
        kind,
        id_key,
        identifier,
        read=read,
        edit_modes=edit_modes,
        force_replace=force_replace,
        detail=detail,
        create_instead=create_instead,
    ):
        raise_tool_error(problem)
