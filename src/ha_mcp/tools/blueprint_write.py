"""Blueprint write paths for ``ha_manage_blueprints``: ``import`` and ``save``.

Both end in core's ``blueprint/save`` WebSocket command, but they fail for
different reasons and deserve different remedies — an import has already had
its content validated by ``blueprint/import``, so a save failure there is about
the destination, while a direct save is the first time core sees the caller's
YAML. Kept out of ``tools_blueprints`` so that module stays the tool surface
(dispatch, list/get/delete/substitute) and this one owns the write plumbing.
"""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from ..backup_manager import _CAPTURE_TRANSIENT_ERRORS, get_backup_manager
from ..client.exceptions import HomeAssistantCommandError
from ..config import get_global_settings
from ..errors import ErrorCode, create_error_response
from .component_advice import component_unusable_warning
from .component_api import ask_component, component_failed, get_component_caps
from .core_refusals import core_refusal_fields, refusal_code
from .helpers import core_error_message, raise_tool_error

logger = logging.getLogger(__name__)


async def _save_blueprint(
    client: Any,
    domain: str,
    path: str,
    yaml_data: str,
    overwrite: bool,
    *,
    source_url: str | None,
) -> dict[str, Any]:
    """Send ``blueprint/save`` and return Home Assistant's result.

    ``source_url`` is sent only when given: core marks the key
    ``vol.Optional`` and stamps it into the saved blueprint's metadata, so
    forwarding ``None`` would attribute a hand-authored blueprint to a
    source it never came from. The caller maps the refusal this raises — an
    import and a direct save fail for different reasons and offer different
    remedies.
    """
    save_message: dict[str, Any] = {
        "type": "blueprint/save",
        "domain": domain,
        "path": path,
        "yaml": yaml_data,
    }
    if source_url is not None:
        save_message["source_url"] = source_url
    # allow_override only exists on HA >= 2023.12 and the WS schema
    # rejects unknown keys - only send it when actually overwriting
    if overwrite:
        save_message["allow_override"] = True

    result: dict[str, Any] = await client.run_ws_command(save_message)
    return result


# --- save ---------------------------------------------------------------------


def normalize_blueprint_path(path: str) -> str:
    """Return the path ``blueprint/save`` will actually write.

    Core's ``ws_save_blueprint`` appends ``.yaml`` when the path does not end
    with it — ``.yaml`` exactly, so ``foo.yml`` becomes ``foo.yml.yaml``. Every
    write derives its snapshot key and its reported path from this, so a save
    to ``user/motion`` captures and reports ``user/motion.yaml``: the file it
    replaces and the key the store will list, rather than a path no tier can
    read and the store never had.
    """
    return path if path.endswith(".yaml") else f"{path}.yaml"


async def write_blueprint(
    client: Any,
    domain: str,
    path: str,
    yaml_text: str,
    source_url: str | None,
    overwrite: bool,
) -> dict[str, Any]:
    """Write caller-supplied YAML to a blueprint path via blueprint/save."""
    path = normalize_blueprint_path(path)
    warning = await _check_save_compatible(client, domain, path, yaml_text)
    try:
        saved = await _save_blueprint(
            client, domain, path, yaml_text, overwrite, source_url=source_url
        )
    except HomeAssistantCommandError as refusal:
        _raise_save_failure(domain, path, refusal)

    overrides_existing = bool(saved.get("overrides_existing", False))
    result: dict[str, Any] = {
        "success": True,
        "data": {
            "domain": domain,
            "path": path,
            "overrides_existing": overrides_existing,
            "message": (
                "Blueprint saved over the existing file. Everything built on "
                "it was reloaded."
                if overrides_existing
                else "Blueprint saved."
            ),
        },
    }
    if warning:
        result["warnings"] = [warning]
    return result


async def _check_save_compatible(
    client: Any, domain: str, path: str, yaml_text: str
) -> str | None:
    """Refuse YAML Core's own check finds this Home Assistant cannot run.

    ``blueprint/import`` reports ``Blueprint.validate()`` and ``blueprint/save``
    skips it, so the component runs it for the save. Without a component the
    save goes on unchecked, and the returned warning says so. An outdated or
    failing component is the tool's error (``component_failed``), raised
    before the save; with ``legacy_component_fallback`` on it counts as none.
    """
    verdict = await ask_component(
        client, "blueprint_validate", domain=domain, yaml=yaml_text
    )
    # ``validation_errors`` is a list of errors, or None for none; anything
    # else, a missing key included, is malformed: the component's failure.
    errors = verdict.get("validation_errors", False) if verdict else False
    if not isinstance(errors, list | None):
        if verdict is not None:
            component_failed("ha_mcp_tools/blueprint_validate", "malformed reply")
        return component_unusable_warning(
            await get_component_caps(client),
            "the blueprint was saved without Home Assistant's compatibility "
            "check (its homeassistant.min_version)",
        )
    if errors:
        _raise_incompatible(errors, {"domain": domain, "path": path})
    return None


def _raise_incompatible(errors: list[Any], context: dict[str, Any]) -> NoReturn:
    """Refuse with the errors Core's ``Blueprint.validate()`` reported."""
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED,
            "Blueprint failed validation: " + "; ".join(str(e) for e in errors),
            context={**context, "validation_errors": errors},
            suggestions=[
                "The blueprint is not compatible with this Home Assistant installation",
                "Update Home Assistant to satisfy the blueprint's minimum version requirement",
            ],
        )
    )


async def snapshot_before_overwrite(client: Any, domain: str, path: str) -> None:
    """Best-effort pre-write auto-backup of an installed blueprint.

    ``@with_auto_backup`` on the tool covers ``save`` and ``delete``, whose
    target path is a call argument. An overwriting ``import`` only learns the
    destination from ``blueprint/import``, so it captures here — after the
    validation gates and before ``blueprint/save`` — under the same
    ``blueprint_<domain>`` handler and the same best-effort contract.
    """
    settings = get_global_settings()
    if not getattr(settings, "enable_auto_backup", False):
        return
    try:
        await get_backup_manager(client, settings).maybe_snapshot(
            f"blueprint_{domain}", path, tool_name="ha_manage_blueprints"
        )
    except _CAPTURE_TRANSIENT_ERRORS as err:
        logger.warning(
            "Auto-backup: pre-import snapshot of blueprint %r failed (%s) — "
            "import proceeding",
            path,
            err,
        )


def _raise_save_failure(
    domain: str, path: str, refusal: HomeAssistantCommandError
) -> NoReturn:
    """Map a failed blueprint/save onto a structured error.

    Core answers ``already_exists`` when the path is taken and
    ``allow_override`` was not sent, and ``invalid_format`` when the YAML is
    not a valid blueprint for the domain or Core keeps no blueprints for the
    domain. A filesystem failure raises Core's ``os_write_error``, which
    reaches the client as ``home_assistant_error``.
    """
    code = refusal.code
    if code == "already_exists":
        mapped = ErrorCode.RESOURCE_ALREADY_EXISTS
        suggestions = [
            (
                f'Pass overwrite=True to replace it: ha_manage_blueprints(action="save", '
                f'domain="{domain}", path="{path}", yaml=..., overwrite=True)'
            ),
            "Or save under a different path to keep both",
        ]
    elif code == "invalid_format":
        mapped = ErrorCode.VALIDATION_FAILED
        suggestions = [
            (
                f"The YAML must be a complete {domain} blueprint with a "
                "'blueprint:' section declaring its domain and inputs"
            ),
            (
                'Start from an installed one: ha_manage_blueprints(action="get", '
                f'domain="{domain}", path=...)'
            ),
        ]
    else:
        mapped = ErrorCode.SERVICE_CALL_FAILED
        suggestions = [
            "Check the Home Assistant logs for the underlying error",
            "Verify the blueprints directory is writable",
        ]
    raise_tool_error(
        create_error_response(
            mapped,
            core_error_message(refusal),
            context={"domain": domain, "path": path, **core_refusal_fields(refusal)},
            suggestions=suggestions,
        )
    )


# --- import -------------------------------------------------------------------


async def import_blueprint(client: Any, url: str, overwrite: bool) -> dict[str, Any]:
    """Validate a blueprint URL through core, then persist it to disk."""
    try:
        result_data = await client.run_ws_command(
            {"type": "blueprint/import", "url": url}
        )
    except HomeAssistantCommandError as refusal:
        _raise_import_failure(url, refusal)

    suggested_filename = result_data.get("suggested_filename", "")
    raw_data = result_data.get("raw_data", "")
    blueprint_meta = (result_data.get("blueprint") or {}).get("metadata") or {}
    domain = blueprint_meta.get("domain", "automation")

    if not suggested_filename or not raw_data:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Blueprint validated but no filename or YAML data was returned",
                context={"url": url},
                suggestions=[
                    "This may indicate an incompatible blueprint format",
                    "Try a different blueprint URL",
                ],
            )
        )

    # HA's blueprint/import returns suggested_filename without the extension
    # (e.g. "user/blueprint_name"); resolve it to the path blueprint/save
    # writes before the snapshot and the store checks key on it.
    suggested_filename = normalize_blueprint_path(suggested_filename)

    _assert_importable(url, result_data, suggested_filename, domain, overwrite)

    # Every overwriting import captures, not only one core reported as
    # existing: core answers ``exists=false`` for an installed file that
    # failed to load, and ``allow_override`` replaces that file just the
    # same. A destination that truly is absent has nothing to read, so the
    # capture skips on its own.
    if overwrite:
        await snapshot_before_overwrite(client, domain, suggested_filename)

    # Save the blueprint to disk (blueprint/import only validates)
    try:
        saved = await _save_blueprint(
            client, domain, suggested_filename, raw_data, overwrite, source_url=url
        )
    except HomeAssistantCommandError as refusal:
        _raise_import_save_failure(url, suggested_filename, refusal)
    overrides_existing = saved.get("overrides_existing", False)

    return {
        "success": True,
        "data": {
            "url": url,
            "imported_blueprint": {
                "path": suggested_filename,
                "domain": domain,
                "name": blueprint_meta.get("name"),
                "description": blueprint_meta.get("description"),
            },
            "overrides_existing": overrides_existing,
            "message": (
                "Blueprint re-imported successfully. Everything built on it "
                "was reloaded."
                if overrides_existing
                else "Blueprint imported successfully. Use "
                'ha_manage_blueprints(action="list") to see all installed '
                "blueprints."
            ),
        },
    }


def _raise_import_failure(url: str, refusal: HomeAssistantCommandError) -> NoReturn:
    """Raise a rejected blueprint/import, coded by Core's own error code.

    The last two suggestions are the network-side remedies the old
    ``ha_import_blueprint`` carried on its exception handler: importing is
    the one action that makes Home Assistant reach the internet, so they
    belong here rather than on the consolidated tool's generic handler,
    where they would be offered for a failed list or delete too.
    """
    suggestions = [
        "Verify the URL is accessible",
        "Ensure the URL points to a valid blueprint YAML file",
        "Check if the blueprint format is compatible with your Home Assistant version",
        "Ensure Home Assistant has internet access",
        "Try importing from a different source (GitHub, Community, direct URL)",
    ]
    raise_tool_error(
        create_error_response(
            refusal_code(refusal),
            core_error_message(refusal),
            context={"url": url, **core_refusal_fields(refusal)},
            suggestions=suggestions,
        )
    )


def _raise_import_save_failure(
    url: str, path: str, refusal: HomeAssistantCommandError
) -> NoReturn:
    """Map a blueprint/save failure on the import path onto a structured error.

    Import validated the blueprint through core before writing it, so the
    remaining failure is about the destination, not the content.
    """
    suggestions = [
        "The blueprint was validated but could not be saved to disk",
        'Use ha_manage_blueprints(action="list") to check if it already exists',
    ]

    # Reachable despite the early exists check: a race between
    # import and save, or an installed file that failed to load
    # (core reports exists=false for those)
    already_exists = refusal.code == "already_exists"
    if already_exists:
        suggestions.insert(
            0,
            "A blueprint with this path already exists - pass overwrite=true to re-import it",
        )

    raise_tool_error(
        create_error_response(
            ErrorCode.RESOURCE_ALREADY_EXISTS
            if already_exists
            else ErrorCode.SERVICE_CALL_FAILED,
            core_error_message(refusal),
            context={"url": url, "path": path, **core_refusal_fields(refusal)},
            suggestions=suggestions,
        )
    )


def _assert_importable(
    url: str,
    result_data: dict[str, Any],
    suggested_filename: str,
    domain: str,
    overwrite: bool,
) -> None:
    """Enforce the two gates blueprint/save does not re-run itself."""
    # blueprint/save does not re-run these checks (currently the
    # blueprint's min Home Assistant version) - without this gate an
    # unsupported blueprint saves cleanly and reports success
    validation_errors = result_data.get("validation_errors")
    if validation_errors:
        _raise_incompatible(validation_errors, {"url": url})

    # blueprint/import reports whether the target path is already
    # installed - fail early with a re-import hint instead of letting
    # blueprint/save reject the write
    if result_data.get("exists") and not overwrite:
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_ALREADY_EXISTS,
                f"Blueprint already exists at '{suggested_filename}'. "
                "Pass overwrite=true to re-import it.",
                context={
                    "url": url,
                    "path": suggested_filename,
                    "domain": domain,
                },
                suggestions=[
                    (
                        'Call ha_manage_blueprints(action="import", overwrite=True) to update '
                        "the installed blueprint"
                    ),
                    (
                        'Use ha_manage_blueprints(action="get") to inspect the currently '
                        "installed version"
                    ),
                ],
            )
        )
