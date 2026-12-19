"""HA-MCP's safeguards on an app's settings before Supervisor validates and saves them."""

from collections.abc import Iterable
from typing import Any

from ..errors import create_validation_error
from ..redaction import (
    collect_addon_secret_values,
    redaction_enabled,
    register_known_secret_values,
    sentinel_option_keys,
)
from .helpers import raise_tool_error


def validate_action_options(
    action: str | None,
    options: dict[str, Any] | None,
    option_actions: Iterable[str],
) -> None:
    """HA-MCP's policies on the payload an action forwards. Supervisor or Core
    judges the keys themselves."""
    if options is None:
        return
    if (action or "").strip().lower() not in option_actions:
        raise_tool_error(
            create_validation_error(
                "action_options applies only to these actions: "
                + ", ".join(sorted(option_actions))
                + ".",
                parameter="action_options",
            )
        )
    if options.get("background", False) is not False:
        raise_tool_error(
            create_validation_error(
                "HA-MCP waits for each app action to finish, so background=true "
                "is not supported.",
                parameter="action_options",
            )
        )


def reject_redacted_options(submitted: dict[str, Any], parameter: str) -> None:
    """A redaction placeholder is never written back as a credential. This runs
    whether or not redaction is on now: the placeholder may come from an
    earlier read (#2157)."""
    if placeholders := sentinel_option_keys(submitted):
        raise_tool_error(
            create_validation_error(
                "options contains redaction placeholder values for: "
                + ", ".join(placeholders)
                + ". For a partial update omit those fields. A full replacement needs their real values.",
                parameter=parameter,
            )
        )


def prepare_app_options(
    slug: str, info: dict[str, Any], submitted: dict[str, Any], *, merge: bool
) -> dict[str, Any]:
    """The options Supervisor validates and saves: ``submitted`` merged into the
    saved options (``merge``, where ``None`` drops a key) or replacing them.
    Their secret values are registered for redaction."""
    current = info.get("options") or {}
    candidate = dict(current) if merge else {}
    for name, value in submitted.items():
        if merge and value is None:
            candidate.pop(name, None)
        elif merge and isinstance(value, dict) and isinstance(current.get(name), dict):
            candidate[name] = {**current[name], **value}
        else:
            candidate[name] = value

    schema = info.get("schema")
    if isinstance(schema, list) and redaction_enabled():
        register_known_secret_values(
            collect_addon_secret_values(current, schema, slug)
            | collect_addon_secret_values(candidate, schema, slug)
        )
    return candidate


def build_config_payload(
    options: dict[str, Any] | None,
    network: dict[str, Any] | None,
    boot: str | None,
    auto_update: bool | None,
    watchdog: bool | None,
    configuration: dict[str, Any] | None,
) -> dict[str, Any]:
    """The settings payload: ``configuration`` as given, or one built from the
    partial fields. The two are not combined."""
    config_data: dict[str, Any] = {}
    if options:
        config_data["options"] = options
    if network:
        config_data["network"] = network
    if boot is not None:
        config_data["boot"] = boot
    if auto_update is not None:
        config_data["auto_update"] = auto_update
    if watchdog is not None:
        config_data["watchdog"] = watchdog
    if configuration is not None:
        if not configuration or config_data:
            raise_tool_error(
                create_validation_error(
                    "Supply a nonempty configuration object on its own, or use the partial configuration fields.",
                    parameter="configuration",
                )
            )
        return dict(configuration)
    return config_data
