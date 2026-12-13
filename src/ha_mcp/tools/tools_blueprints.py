"""
Blueprint management tools for Home Assistant.

This module provides a single tool for the blueprint lifecycle: listing,
reading, importing, saving, deleting, and rendering a standalone config from an
installed blueprint, in every domain Core keeps blueprints for. The import and
save write paths live in ``blueprint_write``; the YAML-text tier ladder in
``blueprint_sources``.
"""

import logging
from typing import Annotated, Any, Literal, NamedTuple, NoReturn

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..client.rest_client import HomeAssistantConnectionError
from ..errors import ErrorCode, create_error_response
from .auto_backup import with_auto_backup
from .blueprint_sources import parse_blueprint_body, resolve_blueprint_source
from .blueprint_substitute import substitute_blueprint
from .blueprint_write import (
    error_code,
    error_text,
    import_blueprint,
    normalize_blueprint_path,
    write_blueprint,
)
from .coercion import JSON_STRING_COERCION
from .component_advice import COMPONENT_INSTALL_HINT
from .component_api import ask_component, component_failed
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .tool_hints import write_hints

logger = logging.getLogger(__name__)


def blueprint_snapshot_target(kw: dict[str, Any]) -> str:
    """The blueprint path a ``save`` or ``delete`` call will act on.

    ``blueprint/save`` appends ``.yaml`` to a path without it, so the pre-write
    snapshot of a ``save`` keys on that normalised path — the file the write
    replaces. ``blueprint/delete`` takes the store key verbatim and the tool
    refuses any path that is not one, so a delete keys on the argument as given.
    """
    path = kw.get("path") or ""
    if kw.get("action") == "save" and path:
        return normalize_blueprint_path(path)
    return path


class BlueprintConsumers(NamedTuple):
    """Who uses a blueprint, and whether Home Assistant actually said.

    ``answered`` false means the lookup could not be consulted, NOT that
    nothing uses the blueprint -- the whole point of returning it is that
    an empty ``entity_ids`` must never be reported as "nothing uses this".
    """

    entity_ids: list[str]
    answered: bool


# HA-MCP's own config tools for a blueprint's consumers, and the parameter
# each set tool keys its target on. Consumers in another domain (template
# entities) are configured in YAML.
_CONSUMER_ID_PARAMS = {"automation": "entity_id", "script": "script_id"}

# The consumer lookup (the component's, then ``search/related``) is always
# secondary to the action the caller asked for -- it enriches a refused
# delete, or adds ``used_by`` to a get -- so inheriting send_command's 30s
# default would make either hang far longer than the operation itself. Same
# reasoning and same leash as ``smart_search/graph.py``'s
# ``_GRAPH_TIMEOUT_S``. Popped by the client; never reaches Home Assistant.
_RELATED_TIMEOUT_S = 5.0

# Where the component cannot name Core's blueprint domains, an empty answer
# for a domain cannot be told apart from an unregistered one.
_UNCHECKED_DOMAIN = (
    "Home Assistant lists no blueprints for domain '{domain}'. It answers the "
    "same for a domain it keeps no blueprints for, such as a misspelt one; "
    f"the domain could not be checked. {COMPONENT_INSTALL_HINT}"
)


_STORES_UNNAMED = (
    "Only the automation blueprints are listed: the domains Home Assistant "
    "keeps blueprints for could not be named. Pass domain to list another "
    f"store, such as script. {COMPONENT_INSTALL_HINT}"
)

_FILE_NOT_LOADED = (
    "The YAML is the blueprint's file, not the blueprint Home Assistant has "
    "loaded; the two differ if the file changed since its last reload. "
    f"{COMPONENT_INSTALL_HINT}"
)


def _store_domain(domain: str | None) -> str:
    """The store an omitted domain means, for every action but ``list`` and
    ``import``."""
    return "automation" if domain is None else domain


async def _ask_component_safely(
    client: Any, command: str, **params: Any
) -> dict[str, Any] | None:
    """``ask_component``, with a lost reply as the component's failure."""
    try:
        return await ask_component(client, command, **params)
    except HomeAssistantConnectionError as exc:
        # No answer only under the fallback setting.
        component_failed(f"ha_mcp_tools/{command}", repr(exc), exc)
        return None


async def _core_blueprint_domains(client: Any) -> list[str] | None:
    """The domains Core keeps blueprint stores for, or ``None`` when the
    component could not name them."""
    answer = await _ask_component_safely(client, "blueprint_domains")
    domains = answer.get("domains") if answer else None
    return domains if isinstance(domains, list) else None


async def check_blueprint_domain(client: Any, domain: str) -> bool:
    """Refuse a domain Core keeps no blueprint store for.

    True when the component named Core's domains and ``domain`` is one;
    False when it could not say, and Core's own answers go unchecked.
    """
    domains = await _core_blueprint_domains(client)
    if domains is None:
        return False
    if domain not in domains:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"Invalid domain '{domain}'. Home Assistant keeps blueprints "
                f"for: {', '.join(domains) or 'no domain'}",
                context={"domain": domain, "valid_domains": domains},
            )
        )
    return True


async def _refuse_unknown_domain(
    client: Any, _tool_name: str, kwargs: dict[str, Any]
) -> None:
    """``with_auto_backup``'s precheck: no snapshot for a refused domain."""
    # The value the body checks: an empty domain is checked as empty, not as
    # automation.
    await check_blueprint_domain(client, _store_domain(kwargs.get("domain")))


class BlueprintTools:
    """Blueprint management tools for Home Assistant."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @staticmethod
    def _blueprint_rows(
        blueprints_data: dict[str, Any], domain: str
    ) -> list[dict[str, Any]]:
        """One store's rows as Core lists them.

        Each row carries a loaded blueprint's metadata as Core sends it, minus
        its ``input`` (``get`` returns that), or the error of one Core could not
        load, so a broken file still shows up to be repaired.
        """
        blueprints = []
        for bp_path, row in blueprints_data.items():
            blueprint_info: dict[str, Any] = {"path": bp_path, "domain": domain}
            if "metadata" in row:
                blueprint_info.update(
                    {k: v for k, v in row["metadata"].items() if k != "input"}
                )
            else:
                blueprint_info["error"] = row.get("error")
            blueprints.append(blueprint_info)
        return blueprints

    def _format_blueprint_list(
        self, blueprints_data: dict[str, Any], domain: str, domain_checked: bool
    ) -> dict[str, Any]:
        """The ``{"success": True, "data": {...}}`` envelope of one domain's list."""
        blueprints = self._blueprint_rows(blueprints_data, domain)
        result: dict[str, Any] = {
            "success": True,
            "data": {
                "domain": domain,
                "count": len(blueprints),
                "blueprints": blueprints,
            },
        }
        if not blueprints and not domain_checked:
            result["warnings"] = [_UNCHECKED_DOMAIN.format(domain=domain)]
        return result

    async def _list_every_store(self) -> dict[str, Any]:
        """Every store's rows: the stores Core's ``blueprint__list_blueprints``
        walks when no domain is given, in ``blueprint/list``'s order and row
        shape; a store Core fails to list fails the call, as for one domain."""
        named = await _core_blueprint_domains(self._client)
        domains = named if named is not None else ["automation"]
        blueprints = [
            row
            for domain in domains
            for row in self._blueprint_rows(
                await self._fetch_blueprints(domain), domain
            )
        ]
        result: dict[str, Any] = {
            "success": True,
            "data": {
                "domains": domains,
                "count": len(blueprints),
                "blueprints": blueprints,
            },
        }
        if named is None:
            result["warnings"] = [_STORES_UNNAMED]
        return result

    @tool(
        name="ha_manage_blueprints",
        tags={"Blueprints"},
        # import fetches arbitrary URLs; list/get return externally
        # authored blueprint content from an otherwise local read.
        annotations=write_hints(
            "Manage Blueprints", destructive=True, idempotent=False, open_world=True
        ),
    )
    # ``delete`` and ``save`` are the two actions that can destroy an installed
    # blueprint's contents, so both capture first. The snapshot is keyed on the
    # path the write lands on: ``save`` follows core in appending ``.yaml``
    # (``blueprint_snapshot_target``), so an overwriting save of ``user/motion``
    # captures the ``user/motion.yaml`` it replaces instead of a path no tier
    # can read; ``delete`` takes the store key verbatim, as core does. The skip
    # test reads more than ``action``, because two shapes provably cannot
    # destroy anything: an unconfirmed delete changes nothing, and a ``save``
    # without ``overwrite`` either lands on a free path (nothing to snapshot)
    # or is refused by Home Assistant for already existing. Capturing for
    # either would still run an installed-file read (the component command, or
    # the File & YAML Tools service) first, and auto-backup is on by default,
    # so that would fire on every such call. The snapshot never re-fetches
    # ``source_url``: ``_fetch_blueprint`` passes ``source_url=None`` precisely
    # so a restore cannot write different YAML than the write destroyed.
    @with_auto_backup(
        domain_fn=lambda kw: f"blueprint_{kw.get('domain') or 'automation'}",
        id_fn=blueprint_snapshot_target,
        skip_fn=lambda kw: (
            kw.get("action") not in ("delete", "save")
            or (kw.get("action") == "delete" and not kw.get("confirm"))
            or (kw.get("action") == "save" and not kw.get("overwrite"))
        ),
        precheck=_refuse_unknown_domain,
    )
    @log_tool_usage
    async def ha_manage_blueprints(
        self,
        action: Annotated[
            Literal["list", "get", "import", "save", "delete", "substitute"],
            Field(
                description=(
                    "'list' installed blueprints, 'get' one blueprint's "
                    "metadata/inputs/YAML, 'import' one from a URL, 'save' YAML "
                    "text to a blueprint path, 'delete' an installed one, or "
                    "'substitute' to render a standalone config (the UI's "
                    '"Take control")'
                )
            ),
        ],
        domain: Annotated[
            str | None,
            Field(
                description=(
                    "Domain of the Home Assistant blueprint store to use. "
                    "Omitted, 'list' lists every store (only automation, with "
                    "a warning, when the ha_mcp_tools component cannot name "
                    "them) and the other actions use automation. With "
                    "the ha_mcp_tools component, a domain it keeps no blueprints "
                    "for is refused with the ones it has; without it the domain "
                    "goes unchecked and Home Assistant's own answer stands. "
                    "Ignored by "
                    "action='import' — the blueprint file declares its own "
                    "domain."
                ),
                default=None,
            ),
        ] = None,
        path: Annotated[
            str | None,
            Field(
                description=(
                    "Installed blueprint path, e.g. 'homeassistant/motion_light.yaml' "
                    "(action='get' / 'save' / 'delete' / 'substitute'). 'save' "
                    "appends '.yaml' when it is missing, as Home Assistant does."
                ),
                default=None,
            ),
        ] = None,
        url: Annotated[
            str | None,
            Field(
                description=(
                    "URL to import from — GitHub, Home Assistant Community, or a "
                    "direct YAML link (action='import')"
                ),
                default=None,
            ),
        ] = None,
        yaml: Annotated[
            str | None,
            Field(
                description="Blueprint YAML text to write (action='save')",
                default=None,
            ),
        ] = None,
        source_url: Annotated[
            str | None,
            Field(
                description=(
                    "Origin URL to stamp into the saved blueprint's metadata "
                    "(action='save'); omit for a hand-authored blueprint"
                ),
                default=None,
            ),
        ] = None,
        overwrite: Annotated[
            bool,
            Field(
                description=(
                    "Write over an already-installed blueprint "
                    "(action='import' / 'save'). Home Assistant reloads "
                    "everything built on it."
                ),
                default=False,
            ),
        ] = False,
        input: Annotated[  # noqa: A002 — mirrors core's blueprint/substitute key
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Blueprint input values keyed by input name "
                    "(action='substitute'); defaults to {}"
                ),
                default=None,
            ),
        ] = None,
        confirm: Annotated[
            bool,
            Field(
                description="Required confirmation for action='delete'",
                default=False,
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Manage Home Assistant blueprints — list, read, import, save, delete, or render a standalone config.

        One interface for the whole blueprint lifecycle.

        DO NOT use this to create an automation or script FROM a blueprint —
        that is ``ha_config_set_automation`` / ``ha_config_set_script`` with a
        ``use_blueprint`` config. Template entities built on a blueprint are
        configured in YAML.

        To duplicate a blueprint, ``get`` it and ``save`` its ``yaml`` under a
        new ``path``; to edit one in place, ``get`` it, change the text, and
        ``save`` it back to the same ``path`` with ``overwrite=True``.

        ``get`` also reports ``used_by``: the entities built on the blueprint,
        the list the UI shows for it. Check it before deleting — Home Assistant
        refuses to delete a blueprint anything still uses (the error lists the
        consumers), and it goes on counting an automation or script that has
        since taken control of its own config until that item is removed.

        CAVEATS: with the ha_mcp_tools component, ``get`` returns the YAML of
        the blueprint Home Assistant has loaded (``yaml_source`` 'core'): its
        own dump, as every ``save`` writes it, without the file's comments and
        with ``!include`` / ``!env_var`` already resolved. An edit made to the
        file outside Home Assistant shows only after the owning integration
        reloads (e.g. ``automation.reload``); saving the returned text back
        before that overwrites the edit. For a blueprint Home Assistant could
        not load, or when the component cannot serve its copy, the file is read
        when something can — an in-process server, the component's file read,
        the File & YAML Tools entry — or else the blueprint's ``source_url`` is
        downloaded again, which can differ from the installed file;
        ``yaml_source`` names which one answered. Core's blueprint API alone
        exposes metadata only, so a locally authored blueprint on a bare
        install has no readable text. Both writes are snapshotted first when a
        copy can be read, so ``ha_manage_backup(scope="edits")`` can restore
        the previous file. ``substitute`` only renders — it writes nothing, so pass the
        returned config to ``ha_config_set_automation`` /
        ``ha_config_set_script`` to persist it; a template result goes into the
        template entity's YAML configuration. To convert an automation or
        script that ALREADY exists, prefer those tools' ``take_control_of_blueprint=True``:
        it renders with that item's own current inputs and saves the result over
        itself in one call.

        EXAMPLES:
        - List every store: ha_manage_blueprints(action="list")
        - Get one (with its consumers in ``used_by``): ha_manage_blueprints(action="get", path="homeassistant/motion_light.yaml")
        - Import: ha_manage_blueprints(action="import", url="https://example.com/bp.yaml")
        - Edit in place: ha_manage_blueprints(action="save", path="user/motion.yaml", yaml=<edited text>, overwrite=True)
        - Delete: ha_manage_blueprints(action="delete", path="user/motion.yaml", confirm=True)
        - Render standalone: ha_manage_blueprints(action="substitute", path="user/motion.yaml", input={"motion_sensor": "binary_sensor.hall"})

        RELATED TOOLS: ``ha_config_remove_automation`` / ``ha_config_remove_script``
        to clear consumers blocking a delete, ``ha_reload_core`` after editing
        the YAML of a template consumer, ``ha_search`` to find them.
        """
        try:
            if action == "import":
                return await import_blueprint(
                    self._client, self._require(url, "url", action), overwrite
                )
            if action == "list" and domain is None:
                return await self._list_every_store()
            domain = _store_domain(domain)
            domain_checked = await check_blueprint_domain(self._client, domain)
            if action == "list":
                return self._format_blueprint_list(
                    await self._fetch_blueprints(domain), domain, domain_checked
                )
            if action == "get":
                return await self._get_blueprint(
                    domain, self._require(path, "path", action), domain_checked
                )
            if action == "save":
                return await write_blueprint(
                    self._client,
                    domain,
                    self._require(path, "path", action),
                    self._require(yaml, "yaml", action),
                    source_url,
                    overwrite,
                )
            if action == "delete":
                return await self._delete_blueprint(
                    domain, self._require(path, "path", action), confirm, domain_checked
                )
            return await self._substitute_blueprint(
                domain, self._require(path, "path", action), input or {}
            )

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={"action": action, "path": path, "domain": domain, "url": url},
                suggestions=[
                    'Use ha_manage_blueprints(action="list") to see available blueprints',
                    "Verify the blueprint path or import URL is correct",
                    "Check Home Assistant connection",
                ],
            )
            return None  # unreachable: exception_to_structured_error always raises

    # --- Shared validation / lookups --------------------------------------

    @staticmethod
    def _require(value: str | None, name: str, action: str) -> str:
        """Return a required parameter, or raise VALIDATION_MISSING_PARAMETER."""
        if not value:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_MISSING_PARAMETER,
                    f"'{name}' is required for action='{action}'.",
                    context={"action": action, "missing_parameter": name},
                    suggestions=[
                        f"Pass {name} to ha_manage_blueprints(action='{action}', ...)",
                        'Use ha_manage_blueprints(action="list") to see installed blueprints',
                    ],
                )
            )
        return value

    async def _fetch_blueprints(self, domain: str) -> dict[str, Any]:
        """Return the installed blueprint map for ``domain`` via blueprint/list."""
        response = await self._client.send_websocket_message(
            {"type": "blueprint/list", "domain": domain}
        )
        if not response.get("success"):
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    error_text(response, "Failed to query blueprints"),
                    context={"domain": domain},
                )
            )
        return response.get("result", {}) or {}

    @staticmethod
    def _raise_not_found(
        domain: str, path: str, blueprints_data: dict[str, Any], domain_checked: bool
    ) -> NoReturn:
        """Raise RESOURCE_NOT_FOUND naming a sample of the installed paths."""
        # Blueprints listed under the domain show Core keeps a store for it.
        unchecked = (
            []
            if domain_checked or blueprints_data
            else [_UNCHECKED_DOMAIN.format(domain=domain)]
        )
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Blueprint not found: {path}",
                context={
                    "path": path,
                    "domain": domain,
                    "available_blueprints": list(blueprints_data.keys())[:10],
                },
                suggestions=[
                    (
                        f'Use ha_manage_blueprints(action="list", domain="{domain}") '
                        "to see all available blueprints"
                    ),
                    "Check the path format (e.g., 'homeassistant/motion_light.yaml')",
                    *unchecked,
                ],
            )
        )

    # --- Action handlers ---------------------------------------------------

    async def _require_installed(
        self, domain: str, path: str, domain_checked: bool
    ) -> dict[str, Any]:
        """Return the store, having established that ``path`` is in it.

        ``get`` and ``delete`` both have to answer "no such blueprint" before
        doing anything else; the listing is returned for ``get``, which goes on
        to read the entry out of it.
        """
        blueprints_data = await self._fetch_blueprints(domain)
        if path not in blueprints_data:
            self._raise_not_found(domain, path, blueprints_data, domain_checked)
        return blueprints_data

    async def _get_blueprint(
        self, domain: str, path: str, domain_checked: bool
    ) -> dict[str, Any]:
        """Return one blueprint's metadata, parsed body, YAML and consumers.

        ``metadata`` is Core's row as sent, inputs included. ``used_by``
        answers the UI's list of what is built on the blueprint without having
        to attempt a delete and read the refusal. It comes from
        ``_blueprint_consumers``, the lookup a refused delete uses, so the two
        cannot disagree; when nothing answers it, the key is omitted and a
        warning says so rather than letting an absent key read as "nothing
        uses this".
        """
        blueprints_data = await self._require_installed(domain, path, domain_checked)

        blueprint_data = blueprints_data[path]
        data: dict[str, Any] = {"path": path, "domain": domain}
        result: dict[str, Any] = {"success": True, "data": data}

        source_url: str | None = None
        if "metadata" in blueprint_data:
            meta = blueprint_data["metadata"]
            data["metadata"] = meta
            raw_source_url = meta.get("source_url")
            source_url = raw_source_url if isinstance(raw_source_url, str) else None
        else:
            # Core could not load it; the text below is what to repair.
            data["error"] = blueprint_data.get("error")

        # Core's blueprint/list returns metadata only, never a body. The
        # component serves the blueprint Core loaded, which the metadata
        # describes; the file can differ until a reload. A blueprint Core could
        # not load, or a component that cannot answer, falls back to the tier
        # ladder in ``blueprint_sources``, which reads the file; where no tier
        # can serve it the response stays Core's row.
        loaded = await _ask_component_safely(
            self._client, "blueprint_yaml", domain=domain, path=path
        )
        text = loaded.get("yaml") if loaded else None
        if isinstance(text, str):
            config = parse_blueprint_body(text)
            if config is not None:
                data["config"] = config
            data["yaml"] = text
            data["yaml_source"] = "core"
        else:
            await self._merge_blueprint_body(result, data, domain, path, source_url)
            file_read = data.get("yaml_source") not in (None, "source_url")
            if "metadata" in blueprint_data and file_read:
                result.setdefault("warnings", []).append(_FILE_NOT_LOADED)

        consumers = await self._blueprint_consumers(domain, path)
        if consumers.answered:
            data["used_by"] = consumers.entity_ids
        else:
            result.setdefault("warnings", []).append(
                "Neither the ha_mcp_tools component nor Home Assistant's "
                "reference lookup answered, so what uses this blueprint is "
                "unknown — 'used_by' is omitted rather than reported as empty. "
                f"{COMPONENT_INSTALL_HINT}"
            )
        return result

    async def _delete_blueprint(
        self, domain: str, path: str, confirm: bool, domain_checked: bool
    ) -> dict[str, Any]:
        """Delete an installed blueprint after confirmation and existence checks."""
        if not confirm:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"Deletion not confirmed. Set confirm=True to delete blueprint '{path}'.",
                    context={"domain": domain, "path": path},
                    suggestions=[
                        (
                            f'Re-run with confirm=True: ha_manage_blueprints(action="delete", '
                            f'domain="{domain}", path="{path}", confirm=True)'
                        ),
                        f'Inspect it first: ha_manage_blueprints(action="get", domain="{domain}", path="{path}")',
                    ],
                )
            )

        await self._require_installed(domain, path, domain_checked)

        response = await self._client.send_websocket_message(
            {"type": "blueprint/delete", "domain": domain, "path": path}
        )
        if not response.get("success"):
            await self._raise_delete_failure(domain, path, response)

        # State verification: core answers blueprint/delete with an empty
        # result, so re-read the store rather than trusting the ack.
        if path in await self._fetch_blueprints(domain):
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    f"Home Assistant reported the delete succeeded, but blueprint "
                    f"'{path}' is still installed.",
                    context={"domain": domain, "path": path},
                    suggestions=[
                        "Check the Home Assistant logs for a filesystem error",
                        "Verify the blueprints directory is writable",
                    ],
                )
            )

        return {
            "success": True,
            "data": {"domain": domain, "path": path, "message": "Blueprint deleted."},
        }

    async def _raise_delete_failure(
        self, domain: str, path: str, response: dict[str, Any]
    ) -> NoReturn:
        """Map a failed blueprint/delete onto a structured error.

        Core raises ``BlueprintInUse`` ("Blueprint in use") while anything
        still references the blueprint. That is a lock, not a service fault,
        so it becomes ``RESOURCE_LOCKED`` carrying the consumers the caller
        has to clear first.
        """
        message = error_text(response, "Failed to delete blueprint")
        # ws_delete_blueprint answers a file failure itself (unknown_error);
        # BlueprintInUse is the one HomeAssistantError the removal raises.
        if error_code(response) != "home_assistant_error":
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    message,
                    context={"domain": domain, "path": path},
                    suggestions=[
                        "Check the Home Assistant logs for the underlying error",
                        f'Verify the blueprint exists: ha_manage_blueprints(action="list", domain="{domain}")',
                    ],
                )
            )

        consumers = await self._blueprint_consumers(domain, path)
        suggestions = [
            *self._consumer_remedies(domain),
            (
                f'Then retry: ha_manage_blueprints(action="delete", domain="{domain}", '
                f'path="{path}", confirm=True)'
            ),
        ]
        if consumers.answered:
            detail = (
                f"in use by {', '.join(consumers.entity_ids)}"
                if consumers.entity_ids
                else "reported as in use by Home Assistant"
            )
        else:
            detail = "reported as in use by Home Assistant"
            suggestions.insert(
                0,
                "What uses it could not be looked up: neither the ha_mcp_tools "
                "component nor Home Assistant's reference lookup answered. Try "
                f'ha_search(query="{path}"). {COMPONENT_INSTALL_HINT}',
            )
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_LOCKED,
                f"Blueprint '{path}' cannot be deleted: {detail}.",
                context={
                    "domain": domain,
                    "path": path,
                    "in_use_by": consumers.entity_ids,
                },
                suggestions=suggestions,
            )
        )

    @staticmethod
    def _consumer_remedies(domain: str) -> list[str]:
        """How to free a blueprint its consumers hold: with HA-MCP's tools
        where it has them, otherwise in YAML."""
        id_param = _CONSUMER_ID_PARAMS.get(domain)
        if id_param is None:
            return [
                (
                    f"Edit the YAML configuration of the {domain} entities that use "
                    "it: remove them, or re-point them at another blueprint"
                ),
                (
                    f'Reload them so Home Assistant sees the change: ha_reload_core(target="{domain}")'
                ),
            ]
        remove_tool = f"ha_config_remove_{domain}"
        set_tool = f"ha_config_set_{domain}"
        return [
            (
                f"Delete the {domain}s that use it with {remove_tool}, or re-point "
                f"them at another blueprint with {set_tool}"
            ),
            (
                f"Removing the {domain}s is what frees the blueprint. Taking "
                f"control of them ({set_tool}({id_param}=<{domain} id>, "
                "take_control_of_blueprint=True)) "
                "converts them to standalone configs but does NOT release the "
                f"blueprint: Home Assistant keeps counting a converted {domain} "
                "as a user until it is removed"
            ),
        ]

    async def _blueprint_consumers(self, domain: str, path: str) -> BlueprintConsumers:
        """Ask Home Assistant which entities use ``path``.

        The component answers with the lookup the owning integration uses
        itself, for every domain that has one; ``search/related`` has
        automation and script blueprints only, so without the component the
        consumers of a template blueprint are unknown.
        """
        answer = await _ask_component_safely(
            self._client,
            "blueprint_consumers",
            domain=domain,
            path=path,
            _wait_timeout=_RELATED_TIMEOUT_S,
        )
        entity_ids = answer.get("entity_ids") if answer else None
        if isinstance(entity_ids, list):
            return BlueprintConsumers(entity_ids, True)
        return await self._related_consumers(domain, path)

    async def _related_consumers(self, domain: str, path: str) -> BlueprintConsumers:
        """Ask HA's reference graph which entities use ``path``.

        Only the bucket named by the blueprint's own domain is read. Core's
        ``_async_search_automation_blueprint`` / ``_async_search_script_blueprint``
        fill just that one today, but the result is an open dict: were core to
        start returning related entities, devices or areas, unioning every
        bucket would list unrelated ids as blueprint consumers.

        ``answered`` is False when the ``search/related`` lookup itself could
        not be consulted, so the caller can say "unknown consumers" instead of
        "no consumers".
        """
        try:
            response = await self._client.send_websocket_message(
                {
                    "type": "search/related",
                    "item_type": f"{domain}_blueprint",
                    "item_id": path,
                    "_wait_timeout": _RELATED_TIMEOUT_S,
                },
                # Core's search has no item type for some blueprint domains
                # (template); that refusal is an expected "unknown".
                expected_error_codes=frozenset({"invalid_format"}),
            )
        except HomeAssistantConnectionError as exc:
            # The only class that escapes ``send_websocket_message``: it turns
            # every no-answer failure into this one and returns HA's own
            # rejections as a ``success: False`` envelope, handled below. A
            # wider catch here could only swallow a bug in this module and
            # report it as "consumers unknown".
            logger.debug("search/related failed for blueprint %s: %r", path, exc)
            return BlueprintConsumers([], False)
        if not isinstance(response, dict) or not response.get("success"):
            logger.debug("search/related rejected for blueprint %s: %r", path, response)
            return BlueprintConsumers([], False)
        result = response.get("result") or {}
        if not isinstance(result, dict):
            return BlueprintConsumers([], False)
        consumers = result.get(domain)
        if not isinstance(consumers, list):
            return BlueprintConsumers([], True)
        return BlueprintConsumers(
            sorted({item for item in consumers if isinstance(item, str)}), True
        )

    async def _substitute_blueprint(
        self, domain: str, path: str, blueprint_input: dict[str, Any]
    ) -> dict[str, Any]:
        """Render a blueprint plus inputs into a standalone config.

        The same rendering ``ha_config_set_automation(
        take_control_of_blueprint=True)`` performs, minus the write: this
        returns the config for inspection and leaves the automation alone.
        """
        config = await substitute_blueprint(self._client, domain, path, blueprint_input)
        return {
            "success": True,
            "data": {"domain": domain, "path": path, "config": config},
        }

    async def _merge_blueprint_body(
        self,
        result: dict[str, Any],
        data: dict[str, Any],
        domain: str,
        path: str,
        source_url: str | None,
    ) -> None:
        """Merge the blueprint's body and raw YAML into the response.

        Adds ``config`` (the parsed body) to ``data`` whenever any tier produced
        one, and ``yaml`` + ``yaml_source`` whenever one produced the text —
        never a null key for a tier that found nothing. Warnings go on
        ``result`` instead: the style guide keeps ``warnings`` a top-level
        ``list[str]``, never nested in ``data``. A ``source_url`` answer earns
        its own: that text is a fresh download from the author, not the file on
        disk, so anything changed upstream since the import is in it. The
        component's own "present but could not read the body" warning is
        preserved.
        """
        found = await resolve_blueprint_source(
            self._client, domain, path, source_url=source_url
        )
        if found.config is not None:
            data["config"] = found.config
        if found.text is not None and found.source is not None:
            data["yaml"] = found.text
            data["yaml_source"] = found.source
        warnings = [w for w in (found.warning,) if w]
        if found.source == "source_url":
            warnings.append(
                f"The YAML was re-fetched from {source_url}, not read from the "
                "installed file — it includes any upstream change made since "
                "the blueprint was imported."
            )
        if warnings:
            result.setdefault("warnings", []).extend(warnings)


def register_blueprint_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Home Assistant blueprint management tools."""
    register_tool_methods(mcp, BlueprintTools(client))
