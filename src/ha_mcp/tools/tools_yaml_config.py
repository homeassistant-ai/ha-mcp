"""
Managed YAML configuration editing tools for Home Assistant MCP Server.

Provides a structured, validated tool for editing YAML configuration files
(configuration.yaml and package files) for Home Assistant features that exist
only in YAML and have no REST/WebSocket API equivalent.

**Dependency:** Requires the ha_mcp_tools custom component to be installed.
The tools will gracefully fail with installation instructions if the component is not available.

Feature Flag: Set ENABLE_YAML_CONFIG_EDITING=true to enable.
"""

import logging
import posixpath
from fnmatch import fnmatch
from typing import Annotated, Any, Literal, NoReturn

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
    add_repair_issues,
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
from .tools_filesystem import (
    _assert_mcp_tools_available,
    call_mcp_tools_service,
    is_filesystem_tools_enabled,
)
from .util_helpers import unwrap_service_response
from .yaml_extra_keys import effective_extra_yaml_write_keys

# YAML packages frequently include template sensors, command_line entities,
# and mqtt templates — exactly where template misuse causes the most
# subtle bugs. template-guidelines.md is the relevant default.
_YAML_SKILL_FILES: tuple[str, ...] = ("references/template-guidelines.md",)

logger = logging.getLogger(__name__)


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


def _unsupported_file_suggestions(file: str, custom_path_allowed: Any) -> list[str]:
    """What to do instead of editing ``file``, which ha_config_set_yaml refuses.

    ``custom_path_allowed`` is the component's word on whether its settings UI
    would take the file as a custom path.
    """
    suggestions = []
    if custom_path_allowed and fnmatch(posixpath.normpath(file), "packages/*.yaml"):
        # The file may still be loaded: a package can include it one level deeper.
        suggestions.append(
            "For a new key, use configuration.yaml or a package file Home Assistant "
            "loads. If no loaded file includes this one, nothing in it takes effect: "
            "ask the user to include this file under `homeassistant: packages:` first"
        )
    if not custom_path_allowed:
        rest = (
            "No file tool can change this file: leave anything else in it to the user"
        )
    elif is_filesystem_tools_enabled():
        rest = (
            "Those tools cannot change an item defined in any other YAML file: use "
            "ha_write_file with edits for it. If that refuses the path, ask the "
            "user to add it under Custom filesystem paths in the ha-mcp settings "
            "UI. After the write, run "
            "ha_get_system_health(include=['config_check']) and ha_reload_core: "
            "ha_write_file does neither for configuration files"
        )
    else:
        rest = (
            "Those tools cannot change an item defined in any other YAML file: ask "
            "the user to edit it"
        )
    return [
        *suggestions,
        (
            "For a new item, one Home Assistant stores, such as the UI's items in "
            "automations.yaml, scripts.yaml and scenes.yaml, or a blueprint file, "
            "use its own tool: "
            "ha_config_set_helper (template sensors and every other helper type), "
            "ha_config_set_automation, ha_config_set_script, ha_config_set_scene, "
            "ha_config_set_dashboard or ha_manage_blueprints"
        ),
        rest,
    ]


def _raise_component_failure(
    result: dict[str, Any], context: dict[str, Any]
) -> NoReturn:
    """Raise the component's failure as a structured error.

    ``file_unsupported`` and a failure without an ``error_code`` are the
    component refusing the request. Any other code is not the request's fault:
    the file holds YAML that does not parse as a mapping (``file_invalid``),
    could not be written, or the caller token was refused.
    """
    message = str(result.get("error") or "edit_yaml_config failed")
    code = result.get("error_code")
    if code == "file_invalid":
        error = ErrorCode.CONFIG_INVALID
        suggestions = [
            (
                "This tool edits only a file whose content parses as a mapping: "
                'restore the file with ha_manage_backup(scope="edits"), or ask the '
                "user to repair its YAML"
            )
        ]
    elif code == "file_unsupported":
        error = ErrorCode.VALIDATION_INVALID_PARAMETER
        suggestions = _unsupported_file_suggestions(
            context["file"], result.get("custom_path_allowed")
        )
    elif code:
        error = ErrorCode.SERVICE_CALL_FAILED
        suggestions = ["Check the Home Assistant logs for the detailed error"]
    else:
        error, suggestions = ErrorCode.VALIDATION_INVALID_PARAMETER, None
    raise_tool_error(
        create_error_response(
            error,
            message,
            suggestions=suggestions,
            context={**context, "component_error_code": code} if code else context,
        )
    )


async def _refuse_before_backup(
    client: Any, tool_name: str, kwargs: dict[str, Any]
) -> None:
    """``with_auto_backup``'s ``precheck``. The mandatory backup reads the file
    before the component judges the edit. Where that read is refused the edit is
    too, so a preview asks the component for its refusal, to answer with that
    and not with a failed backup."""
    await refuse_editing_hidden_yaml(client, tool_name, kwargs)
    target = {
        "file": kwargs.get("file") or "configuration.yaml",
        "yaml_path": kwargs.get("yaml_path"),
        "action": kwargs.get("action"),
    }
    read = await call_mcp_tools_service(client, "read_file", {"path": target["file"]})
    if unwrap_service_response(read).get("error_code") != "path_not_allowed":
        return
    preview = unwrap_service_response(
        await call_mcp_tools_service(
            client, "edit_yaml_config", {**target, "require_confirm": True}
        )
    )
    if not preview.get("success", True):
        _raise_component_failure(preview, target)


def _append_yaml_result_warnings(result: dict[str, Any]) -> None:
    """Append the advisory warnings of a preview or a write to ``result`` in place.

    Split out of ``ha_config_set_yaml`` purely to keep the caller's
    complexity down.
    """
    if "reload_error" in result:
        # The write succeeded even when a reload the component ran after it
        # failed, so degrade to a warning instead of masking the partial
        # failure behind a bare success.
        result.setdefault("warnings", []).append(
            f"The file was updated, but a reload failed: {result['reload_error']} "
            f"(reloads run: {result.get('reload_service')}). Fix the cause and "
            "call that reload service again, or restart Home Assistant to apply "
            "the change."
        )
    # The component names the helper flow Home Assistant offers for what was
    # added: deliberately not blocked (git-managed YAML configs are
    # legitimate), since this entry point (utility_meter via raw YAML when the
    # helper tool covered it) is how the #1720 corruption reached a
    # production config.
    if helper := result.get("helper_equivalent"):
        result.setdefault("warnings", []).append(
            f"Best practice: '{helper}' has a storage-mode "
            f"equivalent — ha_config_set_helper(helper_type="
            f"'{helper}') — which avoids "
            "raw YAML file rewrites entirely. Prefer it unless "
            "this configuration is deliberately YAML-managed "
            "(e.g. git-tracked packages)."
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
        precheck=_refuse_before_backup,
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
                    "no other panel serves <url_path>; 'lovelace' replaces the "
                    "default dashboard. "
                    "For themes in themes/*.yaml, use the theme name as it is, "
                    "dots included (content is the mapping of theme variables "
                    "only, without the theme name)."
                ),
            ),
        ],
        action: Annotated[
            Literal["add", "replace", "remove"],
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
                    "the 'themes/*.yaml' and package files Home Assistant loads: "
                    "a theme file configuration.yaml's `frontend: themes:` reads "
                    "(in a folder it binds with `!include_dir_merge_named`, or "
                    "`!include`d there), a package file in a folder it binds with "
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

        Check ``post_action`` in the response. A write *performs* the reloads
        Home Assistant has for it: ``frontend.reload_themes`` for
        ``themes/*.yaml``, otherwise ``<domain>.reload`` for the key's
        integration and for every ``platform`` the edit writes or drops
        whose integration has a platform for that key (a ``sensor:`` entry
        with ``platform: template`` reloads ``template``; a ``scene:`` entry
        with ``platform: homeassistant`` is covered by ``scene.reload``, as
        Home Assistant has no ``homeassistant.reload``). ``post_action`` is
        then ``reload_performed`` with the ``reload_service`` (or
        ``reload_available`` plus ``reload_error``, which for a key names each
        reload that failed as ``<service>: <error>``), and
        ``restart_required`` when no reload exists, or when one such
        platform has none while the others run and are named in
        ``reload_service``, with ``reload_error`` if one of them failed (the
        edit is on disk but not yet fully live; a YAML dashboard always needs
        a restart). After a key's reload,
        ``repair_issues`` lists Home Assistant's ``repairs/list_issues`` rows
        raised by or about the key's integration or one of those platforms
        (an ignored one with ``ignored: true``) and ``reload_log`` the
        warnings and errors its log took in while the reload ran (from any
        integration; Home Assistant merges repeats of one source into one
        entry, which keeps the level of its first message): Home Assistant
        refuses some configurations only when the integration sets up.
        Preserves YAML comments and HA tags
        (``!include``, ``!secret``) on round-trip; ``replace`` swaps the
        subtree as-is.

        Before anything is written, an ``add`` or ``replace`` runs the key's
        integration validation on the key's whole value as the file will
        hold it, and is refused with Core's message when that validation
        raises. Some integrations (template, automation, script) log an
        invalid entry and skip it instead: such an entry is written, and
        ``reload_log`` or ``config_check_invalid_items`` reports it. An entry
        already in the file counts too: fix it with a ``replace`` of the whole
        value or a ``remove``, which this check never refuses. Not validated
        before the write: content Home Assistant cannot load yet (a ``!secret``
        not defined yet), and an integration that is not installed or does not
        load. A theme Home Assistant refuses is
        taken out again and the call refused with its reason.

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

            # Check if custom component is available
            await _assert_mcp_tools_available(self._client)

            extra_keys = await effective_extra_yaml_write_keys(self._client, settings)

            # Build service data
            service_data: dict[str, Any] = {
                "file": file,
                "action": action,
                "yaml_path": yaml_path,
                "disabled_packages_keys": _disabled_packages_keys(settings),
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
                    _raise_component_failure(
                        result,
                        {"file": file, "yaml_path": yaml_path, "action": action},
                    )
                await add_repair_issues(self._client, result)
                await omit_hidden_invalid_items(
                    self._client, "ha_config_set_yaml", result
                )
                _append_yaml_result_warnings(result)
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
