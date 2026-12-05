"""
Managed YAML configuration editing tools for Home Assistant MCP Server.

Provides a structured, validated tool for editing YAML configuration files
(configuration.yaml and package files) for Home Assistant features that exist
only in YAML and have no REST/WebSocket API equivalent.

**Dependency:** Requires the ha_mcp_tools custom component to be installed.
The tools will gracefully fail with installation instructions if the component is not available.

Feature Flag: Set ENABLE_YAML_CONFIG_EDITING=true to enable.
"""

import fnmatch
import logging
import os
from typing import Annotated, Any

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..config import get_global_settings
from ..errors import ErrorCode, create_error_response
from ..strict_bps import BestPracticeKeyParam
from .auto_backup import with_auto_backup
from .config_file_visibility import (
    omit_hidden_invalid_items,
    refuse_editing_hidden_yaml,
)
from .config_write_helpers import (
    attach_skill_content,
    augment_error_dict_with_skill_content,
    augment_tool_error_with_skill_content,
)
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .tool_hints import write_hints
from .tools_filesystem import _assert_mcp_tools_available, call_mcp_tools_service
from .util_helpers import unwrap_service_response
from .yaml_extra_keys import effective_extra_yaml_write_keys

# YAML packages frequently include template sensors, command_line entities,
# and mqtt templates — exactly where template misuse causes the most
# subtle bugs. template-guidelines.md is the relevant default.
_YAML_SKILL_FILES: tuple[str, ...] = ("references/template-guidelines.md",)

logger = logging.getLogger(__name__)

_LOVELACE_DASHBOARD_PREFIX = "lovelace.dashboards."

# Maps a per-key Settings flag onto the yaml_path top-level segment it
# gates. Keep in lockstep with the custom component's
# PACKAGES_ONLY_YAML_KEYS — every key in that frozenset must appear
# here, otherwise a key would silently be unreachable through the
# wrapper. The parity invariant (keys == PACKAGES_ONLY_YAML_KEYS, and
# every value is a real Settings field) is enforced by
# test_yaml_dashboards.py::test_flag_map_matches_packages_only_keys.
YAML_PACKAGES_FLAG_BY_KEY = {
    "automation": "enable_yaml_packages_automation",
    "script": "enable_yaml_packages_script",
    "scene": "enable_yaml_packages_scene",
}

# Keys editable here that ALSO have a storage-mode helper equivalent.
# Deliberately NOT blocked (git-managed YAML configs are legitimate) —
# the response instead carries a reactive routing warning, since this
# exact entry point (utility_meter via raw YAML when the helper tool
# covered it) is how the #1720 corruption reached a production config.
_HELPER_EQUIVALENT_KEYS: dict[str, str] = {
    "template": "template",
    "utility_meter": "utility_meter",
    "group": "group",
}


def _is_preview_only_call(kwargs: dict[str, Any]) -> bool:
    """True when this ha_config_set_yaml call can only return a preview.

    With the confirm flow enabled and no ``confirm_token`` supplied, the
    component returns a diff preview and writes nothing — so the mandatory
    pre-write auto-backup would snapshot for an edit that never happens
    (phantom ``scope="edits"`` entries). A settings failure returns False,
    failing toward capturing a backup.
    """
    if kwargs.get("confirm_token") is not None:
        return False
    try:
        return bool(get_global_settings().enable_yaml_edit_confirm)
    except Exception:  # noqa: BLE001
        return False


def _disabled_packages_keys(settings: Any) -> list[str]:
    """Return the sorted list of PACKAGES_ONLY_YAML_KEYS whose Settings
    flag is currently False.

    Sorted so the value is deterministic in service payloads and test
    assertions; the custom component treats it as a set so order is
    irrelevant on the wire.

    Uses ``getattr`` without a default so a future rename that breaks the
    ``YAML_PACKAGES_FLAG_BY_KEY`` → ``Settings`` mapping raises loudly
    instead of silently treating the key as disabled (a dead toggle).
    """
    return sorted(
        key
        for key, flag in YAML_PACKAGES_FLAG_BY_KEY.items()
        if not getattr(settings, flag)
    )


def _validate_yaml_action_and_content(action: str, content: str | None) -> None:
    """Raise a ToolError if ``action`` is not a recognized action, or if
    ``content`` is missing for an action that requires it.

    Split out of ``ha_config_set_yaml`` purely to keep the caller's
    complexity down; behavior and messages are unchanged.
    """
    # Validate action
    valid_actions = ("add", "replace", "remove")
    if action not in valid_actions:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"Invalid action '{action}'. Must be one of: {', '.join(valid_actions)}",
                suggestions=[
                    "Use action='add' to insert content under a key",
                    "Use action='replace' to overwrite a key's content",
                    "Use action='remove' to delete a key entirely",
                ],
            )
        )

    # Validate content is provided for add/replace
    if action in ("add", "replace") and not content:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"'content' is required for action '{action}'.",
                suggestions=["Provide valid YAML content to insert or replace."],
            )
        )


def _reject_disabled_packages_key(
    yaml_path: str, file: str, settings: Any
) -> tuple[list[str], str, str]:
    """Raise a ToolError if ``yaml_path`` targets a disabled PACKAGES_ONLY
    key in a packages/*.yaml file; otherwise return the values the caller
    needs for the rest of the request (disabled_keys, top_key,
    normalized_target).
    """
    disabled_keys = _disabled_packages_keys(settings)
    top_key = yaml_path.split(".", 1)[0] if yaml_path else ""
    # Per-key gate before the component round trip, for the default packages/
    # folder only ("./packages/x.yaml" and "packages/sub/x.yaml" both
    # normalise/match). The component decides which files are packages (any
    # folder configuration.yaml binds) and applies disabled_packages_keys there;
    # configuration.yaml writes of these keys get its storage-mode-tools advisory.
    normalized_target = os.path.normpath(file)
    is_packages_target = fnmatch.fnmatch(normalized_target, "packages/*.yaml")
    if is_packages_target and top_key in disabled_keys:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                (
                    f"yaml_path key {top_key!r} is disabled. Enable "
                    f"'Allow {top_key} in packages/*.yaml' under "
                    f"YAML config editing in Server Settings to use "
                    f"this key, or use the storage-mode tool "
                    f"(ha_config_set_{top_key})."
                ),
                suggestions=[
                    f"Enable 'Allow {top_key} in packages/*.yaml' under "
                    "YAML config editing in the ha-mcp Server Settings "
                    "panel, then retry.",
                    f"Or use the storage-mode tool ha_config_set_{top_key} "
                    "instead of editing packages YAML directly.",
                ],
                context={
                    "yaml_path": yaml_path,
                    "disabled_key": top_key,
                    "file": file,
                },
            )
        )
    return disabled_keys, top_key, normalized_target


def _component_failure(
    result: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """The component's failure as a structured error.

    A failure with an ``error_code`` (the file could not be written, the
    caller token was refused) is not the request's fault; every other one is
    the component refusing the request.
    """
    message = str(result.get("error") or "edit_yaml_config failed")
    if result.get("error_code"):
        return create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            message,
            suggestions=["Check the Home Assistant logs for the detailed error"],
            context=context,
        )
    return create_error_response(
        ErrorCode.VALIDATION_INVALID_PARAMETER, message, context=context
    )


def _append_yaml_result_warnings(
    result: dict[str, Any], *, action: str, top_key: str, normalized_target: str
) -> None:
    """Append any post-write advisory warnings to ``result`` in place.

    Split out of ``ha_config_set_yaml`` purely to keep the caller's
    complexity down; behavior and messages are unchanged.
    """
    if "reload_error" in result:
        # Theme edits trigger frontend.reload_themes in the
        # component; the file write succeeded even when that
        # reload failed, so degrade to a warning instead of
        # masking the partial failure behind a bare success.
        result.setdefault("warnings", []).append(
            "The file was updated, but "
            f"{result.get('reload_service', 'the reload service')} "
            f"failed: {result['reload_error']}. Re-run the reload "
            '(e.g. ha_reload_core(target="themes")) or restart '
            "Home Assistant to apply the change."
        )
    # themes/*.yaml guard: there the top_key is a THEME NAME, so
    # a theme that happens to be called 'template'/'group'/
    # 'utility_meter' must not draw the helper-routing warning.
    if (
        action in ("add", "replace")
        and top_key in _HELPER_EQUIVALENT_KEYS
        and not fnmatch.fnmatch(normalized_target, "themes/*.yaml")
    ):
        result.setdefault("warnings", []).append(
            f"Best practice: '{top_key}' has a storage-mode "
            f"equivalent — ha_config_set_helper(helper_type="
            f"'{_HELPER_EQUIVALENT_KEYS[top_key]}') — which avoids "
            "raw YAML file rewrites entirely. Prefer it unless "
            "this configuration is deliberately YAML-managed "
            "(e.g. git-tracked packages)."
        )


async def _check_dashboard_url_path_collision(client: Any, yaml_path: str) -> None:
    """Raise a ToolError if a panel other than a YAML dashboard serves the
    requested url_path: Home Assistant registers only one panel per url_path at
    start-up. ``lovelace`` is exempt, a YAML dashboard there replaces the
    default dashboard. A YAML-mode panel there is the entry being edited.

    Only runs for yaml_path values starting with 'lovelace.dashboards.'.
    A failed get_panels lookup warns and skips the check (fail-open) so that a
    transient HA outage doesn't block dashboard creation.
    """
    if not yaml_path.startswith(_LOVELACE_DASHBOARD_PREFIX):
        return
    url_path = yaml_path[len(_LOVELACE_DASHBOARD_PREFIX) :]
    if url_path == "lovelace":
        return
    try:
        response = await client.send_websocket_message({"type": "get_panels"})
        panel = response["result"].get(url_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("get_panels lookup failed (%s); skipping collision check", exc)
        return
    if not isinstance(panel, dict):
        return
    mode = (panel.get("config") or {}).get("mode")
    if mode == "yaml":
        return
    if mode == "storage":
        message = (
            f"A storage-mode dashboard already owns url_path '{url_path}'. Delete "
            "it via ha_config_delete_dashboard or pick a different url_path "
            "before registering a YAML-mode dashboard."
        )
        suggestions = [f"ha_config_delete_dashboard(url_path='{url_path}')"]
    else:
        message = (
            f"Home Assistant already serves the {panel.get('component_name')} "
            f"panel '{url_path}'; pick a different url_path."
        )
        suggestions = []
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            message,
            context={"url_path": url_path},
            suggestions=[
                *suggestions,
                "Pick a different url_path for your YAML-mode dashboard.",
            ],
        )
    )


class YamlConfigTools:
    def __init__(self, client: Any) -> None:
        self._client = client

    @tool(
        name="ha_config_set_yaml",
        tags={"System", "beta"},
        annotations=write_hints(
            "Raw YAML Config Edit", destructive=True, idempotent=False, open_world=False
        ),
    )
    @with_auto_backup(
        domain="yaml",
        id_fn=lambda kw: (
            f"{kw.get('file') or 'configuration.yaml'}::{kw.get('yaml_path') or ''}"
        ),
        mandatory=True,
        skip_fn=_is_preview_only_call,
        precheck=refuse_editing_hidden_yaml,
    )
    @log_tool_usage
    async def ha_config_set_yaml(
        self,
        yaml_path: Annotated[
            str,
            Field(
                description=(
                    "Top-level YAML key to modify. Only a narrow allowlist of "
                    "YAML-only or YAML-heavy integration keys is accepted (e.g., "
                    "'command_line', 'rest', 'shell_command', 'notify', 'knx'). "
                    "For YAML-mode dashboards, "
                    "use the dotted form 'lovelace.dashboards.<url_path>' where "
                    "<url_path> is lowercase and hyphenated (or 'lovelace', which "
                    "replaces the default dashboard) and no other panel serves "
                    "it. For themes in themes/*.yaml, use the theme name "
                    "(simple name without dots; content is the mapping of "
                    "theme variables only, without the theme name)."
                ),
            ),
        ],
        action: Annotated[
            str,
            Field(
                description=(
                    "Action to perform: 'add' (insert content if yaml_path is absent; "
                    "otherwise merge one level deep: a list gets content's items "
                    "appended, a mapping gets content's top-level keys set, "
                    "overwriting same-named ones, so a nested mapping or list under "
                    "such a key is replaced, not merged; mismatched types are "
                    "rejected. For a nested edit, read the whole value of yaml_path, "
                    "not a nested path below it, and use 'replace' with the "
                    "complete edited value), "
                    "'replace' (overwrite yaml_path with content), or 'remove' "
                    "(delete yaml_path entirely)."
                ),
            ),
        ],
        content: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "YAML content for the value under yaml_path. Required for 'add' and "
                    "'replace' actions."
                ),
            ),
        ] = None,
        file: Annotated[
            str,
            Field(
                default="configuration.yaml",
                description=(
                    "Relative path to the YAML config file. Also supports "
                    "'themes/*.yaml' and the package files Home Assistant loads: "
                    "those in a folder configuration.yaml binds with "
                    "`packages: !include_dir_*named`, and a file under packages/ "
                    "that is itself a package (`<name>: !include packages/<file>`)."
                ),
            ),
        ] = "configuration.yaml",
        confirm_token: Annotated[
            str | None,
            Field(
                default=None,
                description=("Confirmation token from a prior preview response."),
            ),
        ] = None,
        MandatoryBPS: Annotated[
            bool,
            Field(default=True),
        ] = True,
        # BestPracticeKey (#1779): consumed by StrictBpsMiddleware, never read
        # here — see strict_bps.py for the declaration contract.
        BestPracticeKey: BestPracticeKeyParam = None,
    ) -> dict[str, Any]:
        """Update raw YAML configuration in configuration.yaml, package files, or themes/*.yaml (LAST RESORT).

        MUST call ha_get_skill_guide OR refer to your locally installed skills first.
        ``template-guidelines.md`` ships under ``skill_content`` by default.

        Destructive, disabled by default. Prefer the dedicated tools:
        ha_config_set_helper for template sensors and every other helper type,
        ha_config_set_automation / ha_config_set_script / ha_config_set_scene
        for storage-mode items.

        Intended for YAML-only integrations with no config-flow or API
        equivalent (command_line, rest, shell_command, notify platforms),
        for integrations with significant YAML-only configuration (knx
        entities in package files), for registering YAML-mode dashboards via
        ``lovelace.dashboards.<url_path>`` (no other ``lovelace.*`` keys),
        and for editing theme files in ``themes/*.yaml``. Themes only load when
        configuration.yaml carries the ``frontend: themes:`` include (e.g.
        ``!include_dir_merge_named themes``); this tool cannot add that include
        (``frontend`` is not an allowed key). ``automation``, ``script`` and
        ``scene`` keys are accepted only when ``file`` is a package file
        and the operator has turned on that key's packages setting (each is
        off by default); writes of those keys to ``configuration.yaml`` are
        rejected; use the storage-mode tools.

        Check ``post_action`` in the response. For ``themes/*.yaml`` this tool
        *performs* the reload itself (``frontend.reload_themes``), so
        ``post_action`` is ``reload_performed`` (or ``reload_available`` plus
        ``reload_error`` if that reload failed). For any other key it is
        ``reload_available`` with the ``reload_service`` to call yourself when
        Home Assistant has ``<key>.reload`` (the key's integration is loaded),
        and ``restart_required`` otherwise; the edit is on disk but not yet
        live. Preserves YAML comments and HA tags (``!include``,
        ``!secret``) on round-trip; ``replace`` swaps the subtree as-is.

        Every applied write then runs Home Assistant's configuration check:
        ``config_check`` is ``ok``, ``warnings``, ``errors`` or
        ``unavailable``, with Core's messages in ``config_check_warnings`` /
        ``config_check_errors`` and the automations and scripts Core refuses
        in ``config_check_invalid_items``. The check covers the whole
        configuration, not only this edit: a message about another file or
        key does not come from this write, so do not undo the write to clear
        it.

        Two-step confirmation (default ON, toggle ENABLE_YAML_EDIT_CONFIRM /
        Server Settings): the first call returns ``preview: true`` with a
        unified ``diff`` of exactly what would change on disk and a
        ``confirm_token`` — nothing is written. Review the diff, then repeat
        the identical call adding ``confirm_token`` to apply. Every applied
        write also returns the final ``diff``. A token mismatch means the file
        changed since the preview (or the token was wrong); use the freshly
        returned token.
        """
        try:
            _validate_yaml_action_and_content(action, content)
            # Read before the first await, as with_auto_backup read it to skip
            # the backup for a preview: a toggle in between must not write.
            settings = get_global_settings()
            require_confirm = settings.enable_yaml_edit_confirm
            # A preview skips with_auto_backup and so its precheck, but its
            # diff shows the file's lines too.
            if require_confirm and confirm_token is None:
                await refuse_editing_hidden_yaml(
                    self._client, "ha_config_set_yaml", {"file": file}
                )

            disabled_keys, top_key, normalized_target = _reject_disabled_packages_key(
                yaml_path, file, settings
            )

            # url_path collision check (only for lovelace.dashboards.*). Skip on
            # `remove` so users can clean up YAML entries that conflict with
            # another panel (e.g., during a migration to storage mode).
            if action in ("add", "replace"):
                await _check_dashboard_url_path_collision(self._client, yaml_path)

            # Check if custom component is available
            await _assert_mcp_tools_available(self._client)

            extra_keys = await effective_extra_yaml_write_keys(self._client, settings)

            # Build service data
            service_data: dict[str, Any] = {
                "file": file,
                "action": action,
                "yaml_path": yaml_path,
                "disabled_packages_keys": disabled_keys,
                "require_confirm": require_confirm,
            }
            if extra_keys:
                service_data["extra_allowed_keys"] = extra_keys
            if content is not None:
                service_data["content"] = content
            if confirm_token is not None:
                service_data["confirm_token"] = confirm_token

            # Call the custom component service (token injected by helper)
            result = await call_mcp_tools_service(
                self._client,
                "edit_yaml_config",
                service_data,
            )

            if isinstance(result, dict):
                result = unwrap_service_response(result)
                if not result.get("success", True):
                    raise_tool_error(
                        _component_failure(
                            result,
                            {"file": file, "yaml_path": yaml_path, "action": action},
                        )
                    )
                await omit_hidden_invalid_items(
                    self._client, "ha_config_set_yaml", result
                )
                _append_yaml_result_warnings(
                    result,
                    action=action,
                    top_key=top_key,
                    normalized_target=normalized_target,
                )
                attach_skill_content(
                    result,
                    # The confirm leg (token supplied) skips the bulky skill
                    # payload: possession of a token proves the caller just
                    # received the preview response that carried it. Preview
                    # and single-call writes keep it — pre-write guidance is
                    # the whole point of MandatoryBPS.
                    MandatoryBPS=MandatoryBPS and confirm_token is None,
                    canonical_files=_YAML_SKILL_FILES,
                    referenced_files=None,
                )
                return result

            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    "Unexpected response format from YAML config service",
                    context={"file": file},
                )
            )

        except ToolError as te:
            raise augment_tool_error_with_skill_content(te, bp_warnings=None) from None
        except Exception as e:  # noqa: BLE001
            error = exception_to_structured_error(
                e,
                context={
                    "tool": "ha_config_set_yaml",
                    "file": file,
                    "action": action,
                    "yaml_path": yaml_path,
                },
                raise_error=False,
            )
            augment_error_dict_with_skill_content(error, bp_warnings=None)
            raise_tool_error(error)
            return None  # raise_tool_error always raises; explicit for CodeQL
        return None  # py/mixed-returns: explicit terminal; error handlers above always raise (NoReturn), unreachable


def register_yaml_config_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register YAML config editing tools with the MCP server.

    Requires ENABLE_YAML_CONFIG_EDITING=true.
    """
    settings = get_global_settings()
    if not settings.enable_yaml_config_editing:
        logger.debug(
            "YAML config tools disabled (set ENABLE_YAML_CONFIG_EDITING=true to enable)"
        )
        return
    logger.info("YAML config editing tools enabled")
    register_tool_methods(mcp, YamlConfigTools(client))
