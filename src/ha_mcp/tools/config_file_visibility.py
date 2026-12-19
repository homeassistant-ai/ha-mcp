"""Enforce-mode guard for config-file reads and changes (``ha_read_file``,
``ha_write_file``, ``ha_delete_file``, ``ha_config_get_yaml``,
``ha_config_set_yaml``, and the file
backups of ``ha_manage_backup(scope="edits")``).

The component's ``read_file`` service applies ``tail_lines`` and ``yaml_path``
itself, and a slice can start anywhere inside a hidden block, so the decision is
made per file: while enforce mode hides a script, scene or automation, the call
is refused when a target file holds any part of a hidden item's definition.
Which file that is, ``!include`` and packages included, only Core's loader
knows, so the component answers from the configuration as Core loads it
(``ha_mcp_tools/config_file_items``). That costs one configuration load per
call, only in enforce mode; the component skips the load for its logs and
``secrets.yaml``.

The check asks about the file as Core loads it now, so a backup keeps the
content after the file stops defining the item: the file tools refuse before
their pre-write snapshot, and the backup tool refuses to read, compare,
restore or take a backup of a file while it defines a hidden item.

A configuration that does not load leaves every file unchecked. The calls that
can repair it (a whole-file write, a confirmed delete, a backup restore) then
run anyway, so the file tools can fix the error; the calls that show a file's
content, tell whether it holds a text (an edits= write) or back it up on
request stay refused.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any, NoReturn

from packaging.version import InvalidVersion, Version

from ..errors import ErrorCode, create_error_response
from ..visibility.hidden_matcher import iter_strings
from .component_api import (
    ComponentDiscoveryError,
    ask_component,
    component_supports,
    get_component_caps,
)
from .helpers import raise_tool_error

if TYPE_CHECKING:
    from ..visibility.identifier_aliases import IdentifierAliases

_CAPABILITY = "config_file_items"
_LOAD_ERROR_SUGGESTIONS = [
    (
        "Fix the error in details: a whole-file ha_write_file, a confirmed "
        "ha_delete_file and a ha_manage_backup restore still run while the "
        "configuration does not load"
    ),
    "Or turn off enforce mode in the ha-mcp settings UI (Entity Visibility tab)",
]
# By default ha_write_file and ha_delete_file cannot reach configuration.yaml
# or package files, the files this tool writes.
_YAML_LOAD_ERROR_SUGGESTIONS = [
    (
        "Fix the error in details by restoring the file from a backup: a "
        'ha_manage_backup(scope="edits") restore still runs while the '
        "configuration does not load"
    ),
    _LOAD_ERROR_SUGGESTIONS[1],
]


async def refuse_reading_hidden_definitions(
    client: Any,
    tool_name: str,
    paths: Iterable[str | None],
    *,
    repairs: bool = False,
    load_error_suggestions: list[str] = _LOAD_ERROR_SUGGESTIONS,
) -> None:
    """Refuse the call when any file in ``paths`` defines a hidden item, or
    when the component or the visibility config cannot tell. ``None`` stands
    for a file that cannot be named (a backup whose file is not known), and is
    refused. A call that ``repairs`` runs when the configuration does not load;
    any other is refused with ``load_error_suggestions``."""
    from ..visibility.enforcement import (
        active_identifier_aliases,
        refuse_hidden_config_file,
    )

    aliases = await active_identifier_aliases(client, tool_name)
    if aliases is None or not (aliases.script_services or aliases.storage_keys):
        return
    paths = list(paths)
    if None in paths:
        _refuse_unchecked(
            tool_name,
            ErrorCode.ENTITY_VISIBILITY_ENFORCED,
            "Which file the backup belongs to is not known.",
        )
    try:
        caps = await get_component_caps(client, strict=True)
    except ComponentDiscoveryError as exc:
        _refuse_unchecked(tool_name, ErrorCode.CONNECTION_FAILED, str(exc))
    if not component_supports(caps, _CAPABILITY):
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_NOT_INSTALLED,
                "While enforce mode hides a script, scene or automation, reading, "
                "changing or backing up a config file needs the ha_mcp_tools "
                "component.",
                context={"tool": tool_name},
            )
        )
    items = await ask_component(client, _CAPABILITY, paths=paths)
    if items is None:
        _refuse_unchecked(
            tool_name,
            ErrorCode.SERVICE_CALL_FAILED,
            None,
            suggestions=[
                'Look for the error in ha_get_logs(source="system")',
                _LOAD_ERROR_SUGGESTIONS[1],
            ],
        )
    if "error" in items:
        if repairs:
            return
        _refuse_unchecked(
            tool_name,
            ErrorCode.CONFIG_INVALID,
            items["error"],
            suggestions=load_error_suggestions,
        )
    if any(
        _hides(aliases, domain, key) for domain, keys in items.items() for key in keys
    ):
        refuse_hidden_config_file(tool_name)


def _hides(aliases: IdentifierAliases, domain: str, key: str) -> bool:
    """Whether a script's key, or a scene's or automation's config id, is a
    hidden item's."""
    if domain == "script":
        return key.casefold() in aliases.script_services
    return key in aliases.storage_keys.get(domain, frozenset())


# What a YAML write's reload reports in Core's own words.
_RELOAD_REPORT_FIELDS = ("repair_issues", "reload_log")


def _core_formatted(value: Any) -> bool:
    """Whether a report entry's own field holds a value Core formats: a log
    level or repair severity (Python's level names), a date or a version.
    Messages and placeholders are lists and mappings, always scanned."""
    if not isinstance(value, str):
        return False
    if value.upper() in logging.getLevelNamesMapping():
        return True
    try:
        datetime.fromisoformat(value)
    except ValueError:
        try:
            Version(value)
        except InvalidVersion:
            return False
    return True


def _reload_report_filter(
    aliases: IdentifierAliases,
) -> Callable[[dict[str, Any]], bool]:
    """A test whether a reload report entry may name a hidden script, scene or
    automation.

    Core names such an item by its alias where it has one, and a one-word
    alias cannot be told from ordinary text: with one of them hidden, every
    entry its domain logged or raised goes. Elsewhere a hidden key or config
    id counts as a whole word in the entry's text (deliberately looser than
    the tools' exact key lookup: a dropped entry is the safe side here).
    """
    hidden_domains = {d for d, keys in aliases.object_ids.items() if keys}
    hidden_domains |= {d for d, keys in aliases.storage_keys.items() if keys}
    keys = aliases.script_services.union(
        *aliases.storage_keys.values(), *aliases.object_ids.values()
    )
    hidden_key = (
        re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, keys))})(?!\w)", re.IGNORECASE)
        if keys
        else None
    )

    def names_hidden(entry: dict[str, Any]) -> bool:
        # A logger is named homeassistant.components.<domain>[.<platform>];
        # any later segment counts, so homeassistant.helpers.script does too.
        origin = {entry.get("domain"), entry.get("issue_domain")}
        origin.update(str(entry.get("name", "")).split(".")[2:])
        if not origin.isdisjoint(hidden_domains):
            return True
        if hidden_key is None:
            return False
        # Every field Core sends: a traceback or a new field can name it too.
        text = " ".join(
            iter_strings([v for v in entry.values() if not _core_formatted(v)])
        )
        return hidden_key.search(text) is not None

    return names_hidden


async def omit_hidden_invalid_items(client: Any, tool_name: str, result: Any) -> None:
    """Leave the items enforce mode hides out of the
    ``config_check_invalid_items`` of a YAML write or an edits restore, as
    collection reads omit them: the list
    names them by key, which the outbound scan does not match. A ``warnings``
    check left with nothing to report becomes ``ok``. For the same reason, an
    entry of a write's ``repair_issues`` or ``reload_log`` that may name a
    hidden item is left out (see ``_reload_report_filter``), and so is one that
    embeds a hidden entity_id or friendly name, which the outbound scan would
    otherwise answer by refusing the whole write."""
    from ..visibility.enforcement import (
        active_hidden_matcher,
        active_identifier_aliases,
        scrub_records,
    )

    if not isinstance(result, dict) or not any(
        result.get(field)
        for field in ("config_check_invalid_items", *_RELOAD_REPORT_FIELDS)
    ):
        return
    aliases = await active_identifier_aliases(client, tool_name)
    if aliases is None:
        return
    reports = [field for field in _RELOAD_REPORT_FIELDS if result.get(field)]
    if reports:
        names_hidden = _reload_report_filter(aliases)
        matcher = await active_hidden_matcher(client, [result[f] for f in reports])
        for field in reports:
            kept = [e for e in result[field] if not names_hidden(e)]
            result[field] = scrub_records(kept, matcher) if matcher else kept
    items = result.get("config_check_invalid_items")
    if not items:
        return
    # An item without an id names nothing hidden, not an item whose id is "None".
    kept = [
        item
        for item in items
        if item["id"] is None or not _hides(aliases, item["domain"], str(item["id"]))
    ]
    if kept:
        result["config_check_invalid_items"] = kept
        return
    del result["config_check_invalid_items"]
    # The component reports "warnings" for invalid items alone: with none left
    # and no warnings text, the check passed.
    if (
        result.get("config_check") == "warnings"
        and "config_check_warnings" not in result
    ):
        result["config_check"] = "ok"


async def refuse_changing_hidden_definitions(
    client: Any, tool_name: str, kwargs: dict[str, Any]
) -> None:
    """Refuse a write or delete of ``kwargs["path"]`` before its snapshot is
    taken (``with_auto_backup``'s ``precheck``). For ``edits=``, which edit
    failed would also tell whether a guessed text is in the file, so it does
    not count as a repair. A missing File & YAML Tools entry, which the user can
    fix, is reported first."""
    from .tools_filesystem import _assert_mcp_tools_available

    await _assert_mcp_tools_available(client)
    await refuse_reading_hidden_definitions(
        client, tool_name, [kwargs["path"]], repairs=kwargs.get("edits") is None
    )


async def refuse_editing_hidden_yaml(
    client: Any, tool_name: str, kwargs: dict[str, Any]
) -> None:
    """Refuse a ``ha_config_set_yaml`` preview or write of ``kwargs["file"]``
    (``with_auto_backup``'s ``precheck``, and the tool itself for a preview).
    Both answers carry a diff of the file's lines, so the edit never counts as
    a repair. A missing File & YAML Tools entry, which the user can fix, is
    reported first."""
    from .tools_filesystem import _assert_mcp_tools_available

    await _assert_mcp_tools_available(client)
    await refuse_reading_hidden_definitions(
        client,
        tool_name,
        [kwargs.get("file") or "configuration.yaml"],
        load_error_suggestions=_YAML_LOAD_ERROR_SUGGESTIONS,
    )


async def refuse_reading_hidden_backup(
    client: Any, domain: str, target: str | None, *, repairs: bool = False
) -> None:
    """Refuse ``ha_manage_backup`` on a backup of a config file that defines a
    hidden item. ``file`` and ``yaml_file`` backups name the file; a ``yaml``
    backup's target is ``{file}::{yaml_path}``; all other domains hold no config
    file and pass. A target that names no file (empty, or a folder) is refused."""
    if domain == "yaml":
        target = (target or "").rpartition("::")[0]
    elif domain not in ("file", "yaml_file"):
        return
    if not target or target.endswith("/"):
        target = None
    await refuse_reading_hidden_definitions(
        client, "ha_manage_backup", [target], repairs=repairs
    )


def _refuse_unchecked(
    tool_name: str,
    code: ErrorCode,
    details: str | None,
    suggestions: list[str] | None = None,
) -> NoReturn:
    raise_tool_error(
        create_error_response(
            code,
            "Could not check whether the file defines a hidden script, scene or "
            "automation, so the call is refused.",
            details=details,
            suggestions=suggestions,
            context={"tool": tool_name},
        )
    )
