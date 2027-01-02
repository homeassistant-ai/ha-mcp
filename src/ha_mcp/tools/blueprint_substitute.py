"""Rendering a blueprint plus its inputs into a standalone config.

``ha_manage_blueprints(action="substitute")`` returns Core's
``blueprint/substitute`` rendering of a blueprint and inputs and writes nothing.
``take_control_of_blueprint=True`` of ``ha_config_set_automation`` and
``ha_config_set_script`` asks that command only for its refusal, and saves the
component's rendering of the stored item, which keeps what the item sets
itself. Both go through here so the failure classification stays identical.
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple, NoReturn

from ..client.exceptions import HomeAssistantCommandError
from ..error_wording import blueprint_missing_input, blueprint_not_loaded
from ..errors import ErrorCode, create_error_response
from .component_advice import raise_component_unusable
from .component_api import ask_component, get_component_caps
from .core_refusals import core_refusal_fields
from .helpers import raise_tool_error

logger = logging.getLogger(__name__)


class TakenControl(NamedTuple):
    """A rendered standalone config, and what it was rendered from.

    ``config_hash`` is of the config the tool READ, not the one it is about to
    write: the write locks against it so an edit landing in between surfaces
    as a conflict rather than a lost update.
    """

    config: dict[str, Any]
    blueprint_path: str
    config_hash: str


def raise_substitute_failure(
    domain: str,
    path: str,
    refusal: HomeAssistantCommandError,
    *,
    take_control: bool = False,
) -> NoReturn:
    """Map a failed ``blueprint/substitute`` onto a structured error.

    Core answers a blueprint it cannot render with ``unknown_error`` whatever
    the cause, so under that code the wording tells the causes apart
    (``error_wording``). ``invalid_format`` is Core refusing the request
    itself (its schema, or a domain it keeps no blueprints for), and its text
    says which; any other code is reported as it came.
    """
    message = str(refusal)
    core_code = refusal.code
    lowered = message.lower() if core_code == "unknown_error" else ""
    if core_code == "invalid_format":
        code = ErrorCode.VALIDATION_INVALID_PARAMETER
        suggestions = (
            []
            if path or not take_control
            else [
                (
                    "Take control needs a config built from a blueprint (one "
                    "with 'use_blueprint'); edit any other with config or "
                    "python_transform"
                )
            ]
        )
    elif blueprint_missing_input(lowered):
        code = ErrorCode.VALIDATION_FAILED
        suggestions = [
            (
                f'Read the required inputs: ha_manage_blueprints(action="get", '
                f'domain="{domain}", path="{path}")'
            ),
            "Pass every required input in the input dict",
        ]
    elif blueprint_not_loaded(lowered):
        code = ErrorCode.RESOURCE_NOT_FOUND
        suggestions = [
            (
                f'Use ha_manage_blueprints(action="list", domain="{domain}") to see '
                "installed blueprints"
            ),
            "Check the path format (e.g., 'homeassistant/motion_light.yaml')",
        ]
    else:
        code = ErrorCode.SERVICE_CALL_FAILED
        suggestions = [
            "Check the Home Assistant logs for the underlying error",
            "Verify the input values match the blueprint's selectors",
        ]
    raise_tool_error(
        create_error_response(
            code,
            message,
            context={"domain": domain, "path": path, **core_refusal_fields(refusal)},
            suggestions=suggestions,
        )
    )


async def substitute_blueprint(
    client: Any, domain: str, path: str, blueprint_input: dict[str, Any]
) -> dict[str, Any]:
    """Render ``path`` plus ``blueprint_input`` into a standalone config."""
    try:
        result = await client.run_ws_command(
            {
                "type": "blueprint/substitute",
                "domain": domain,
                "path": path,
                "input": blueprint_input,
            }
        )
    except HomeAssistantCommandError as refusal:
        raise_substitute_failure(domain, path, refusal, take_control=True)
    config = result.get("substituted_config")
    if config is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                f"Home Assistant returned no substituted config for blueprint '{path}'.",
                context={"domain": domain, "path": path},
            )
        )
    if not isinstance(config, dict):
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Home Assistant returned a substituted config that is not a "
                f"mapping for blueprint '{path}'.",
                context={"domain": domain, "path": path},
            )
        )
    return config


def _blueprint_reference(config: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """The path and input of the blueprint ``config`` is built on; no path for
    a standalone config, which Core then refuses to render."""
    use_blueprint = config.get("use_blueprint")
    if not isinstance(use_blueprint, dict):
        return None, {}
    blueprint_input = use_blueprint.get("input")
    return (
        use_blueprint.get("path"),
        blueprint_input if isinstance(blueprint_input, dict) else {},
    )


async def take_control_config(
    client: Any, domain: str, identifier: str, current_config: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Render a blueprint-backed config into the standalone config that replaces it.

    Returns ``(config, blueprint_path)`` -- the caller reports the path as what
    the config no longer references, so it is read here rather than by each
    tool re-deriving it.

    What it keeps of its own is Core's to say: the component answers the
    rendering of Core's own check of the stored config. ``blueprint/substitute``
    is asked first, for its refusal of a config that cannot be rendered.
    ``identifier`` is the item's key in the domain's config file.
    """
    path, blueprint_input = _blueprint_reference(current_config)
    await substitute_blueprint(client, domain, path, blueprint_input)

    taken = await ask_component(
        client,
        "blueprint_take_control",
        domain=domain,
        key=identifier,
        config=current_config,
    )
    if taken is None:
        raise_component_unusable(
            await get_component_caps(client),
            "taking control of a blueprint is unavailable",
        )
    logger.debug("took control of %s %s from blueprint %s", domain, identifier, path)
    return taken["config"], path


def validate_write_modes(
    domain: str,
    id_param: str,
    id_value: str | None,
    config: dict[str, Any] | None,
    python_transform: str | None,
    take_control_of_blueprint: bool,
) -> None:
    """Reject combinations of the three mutually exclusive write modes.

    Lives here because take control is what made the automation and script
    tools' validation identical: both gained the same third mode, with the
    same reason it cannot be paired with either of the other two. ``id_param``
    is the caller-facing name of the target ("entity_id" for automations,
    "script_id" for scripts) so the error names the argument the caller
    actually passed.
    """
    if config is not None and python_transform is not None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Cannot use both config and python_transform simultaneously",
                suggestions=[
                    "Use only ONE of: config or python_transform",
                    "config: Full replacement",
                    (
                        "python_transform: Python-based edits (recommended for "
                        f"existing {domain}s)"
                    ),
                ],
                context={"action": "set", id_param: id_value},
            )
        )

    if take_control_of_blueprint and (
        config is not None or python_transform is not None
    ):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"take_control_of_blueprint replaces the {domain} with its own "
                "rendered config, so it cannot be combined with config or "
                "python_transform.",
                suggestions=[
                    (
                        "Take control first, then edit the standalone config in "
                        "a second call"
                    ),
                    (
                        "Preview the rendering of the blueprint alone with ha_manage_blueprints"
                        f'(action="substitute", domain="{domain}", path=..., input=...) if you only '
                        f"want to see it; what the {domain} sets itself is not in it"
                    ),
                ],
                context={"action": "take_control", id_param: id_value},
            )
        )
