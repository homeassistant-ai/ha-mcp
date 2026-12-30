"""Credentials in Home Assistant's own configs, redacted under ``redact_secrets`` (#3293, #3298).

A webhook trigger's id lets whoever knows it run the automation. Core keeps it
as ``webhook_id`` beside ``trigger: webhook`` or ``platform: webhook``: in a
config, in a run's trigger variables, in the edit backups' JSON-Patch ops, and
in Core's own list of registered webhooks (``webhook/list``). Home Assistant
Cloud's ``cloud/status`` lists the webhooks it forwards to by id, each with the
public URL that runs it.
The automatic-backup settings' ``create_backup.password`` is the backup
encryption key; Core's backup diagnostics redact it too. It is replaced with the
flag off as well (#3573): the backup tools read the key themselves, and Core
keeps the stored one when an update leaves it out. A lock's or alarm
panel's entity registry options hold the ``default_code`` that opens or
disarms it, in plain text, under the entity's domain. It is replaced under
every domain of an entity's options, so no list of the domains Core reads a
code for is kept here.

Each is replaced where the config's own shape names it. A config built from a
blueprint holds a webhook id only as an input, so Core renders the blueprint
(``blueprint/substitute``) to say which inputs become one; when Core cannot
render it, or a template builds the id, every input of that config is withheld. The backup key joins the
known-value scrub. Webhook ids do not: people choose readable ones, and
scrubbing ``doorbell`` from every response would hide ``binary_sensor.doorbell``.
Nor does a code: a short PIN such as ``1234`` would be scrubbed from every
number. Another config's own ``default_code`` key, such as an automation
variable, stays readable.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Iterator
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .errors import ErrorCode
from .redaction import (
    HIDDEN_BACKUP_KEY,
    harvest_secret_strings,
    is_sentinel,
    redaction_enabled,
    sentinel_for,
    sentinel_replacement,
)

logger = logging.getLogger(__name__)

# The domains whose blueprints can hold a webhook trigger.
_BLUEPRINT_DOMAINS = ("automation", "script")

# The entity option of a lock or an alarm panel that holds its code; Core keeps
# an entity's options per domain, beside its ``entity_id``.
# ``options_succeeded`` is ha_set_entity's own copy of the domains it wrote.
_DEFAULT_CODE = "default_code"
_OPTIONS_KEYS = ("options", "options_succeeded")
# A JSON-Patch path, from an entity entry's root, into one domain of its
# options or to that domain's code.
_OPTIONS_PATCH = re.compile(r"/options/[^/]+(?P<code>/default_code)?")

# What makes Core read a string as a template (its ``is_template_string``).
_TEMPLATE_MARKERS = ("{{", "{%", "{#")


def _dicts(obj: Any) -> Iterator[dict[str, Any]]:
    """Every dict in a JSON-shaped object."""
    stack = [obj]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            yield item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _is_webhook_trigger(node: dict[str, Any]) -> bool:
    return "webhook_id" in node and "webhook" in (
        node.get("trigger"),
        node.get("platform"),
    )


def _is_registered_webhook(node: dict[str, Any]) -> bool:
    """An entry of Core's ``webhook/list``, which names every registered webhook."""
    return "webhook_id" in node and "domain" in node and "allowed_methods" in node


def _is_cloudhooks(value: Any) -> bool:
    """The ``cloudhooks`` of Home Assistant Cloud's preferences: keyed by webhook
    id, each entry with the public URL that runs the webhook."""
    return isinstance(value, dict) and any(
        isinstance(hook, dict) and "cloudhook_url" in hook for hook in value.values()
    )


def _is_patch(node: dict[str, Any]) -> bool:
    """A JSON-Patch op that writes a value."""
    return "op" in node and "value" in node and isinstance(node.get("path"), str)


def _is_webhook_id_patch(node: dict[str, Any]) -> bool:
    """A JSON-Patch op on a ``webhook_id`` key, which only a webhook trigger has."""
    return _is_patch(node) and node["path"].endswith("/webhook_id")


def _options_patch(node: dict[str, Any]) -> re.Match[str] | None:
    """The match when a JSON-Patch op writes one domain of an entity's options
    or that domain's code."""
    if not _is_patch(node):
        return None
    return _OPTIONS_PATCH.fullmatch(node["path"])


def default_code_redacted(options: dict[str, Any] | None) -> dict[str, Any] | None:
    """One domain's entity options with their ``default_code`` replaced while
    ``redact_secrets`` is on, for text the response redaction cannot read."""
    if not options or not redaction_enabled() or _DEFAULT_CODE not in options:
        return options
    return {**options, _DEFAULT_CODE: sentinel_replacement(options[_DEFAULT_CODE])}


def _blueprint_reference(node: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """``(path, input)`` of a config built from a blueprint that takes inputs."""
    use_blueprint = node.get("use_blueprint")
    if not isinstance(use_blueprint, dict):
        return None
    path, blueprint_input = use_blueprint.get("path"), use_blueprint.get("input")
    if isinstance(path, str) and isinstance(blueprint_input, dict):
        return path, blueprint_input
    return None


def _webhook_ids(obj: Any) -> set[str]:
    return {
        node["webhook_id"]
        for node in _dicts(obj)
        if _is_webhook_trigger(node)
        and isinstance(node["webhook_id"], str)
        and not is_sentinel(node["webhook_id"])
    }


def _has_non_text_webhook_id(obj: Any) -> bool:
    return any(
        _is_webhook_trigger(node)
        and node["webhook_id"] is not None
        and not isinstance(node["webhook_id"], str)
        for node in _dicts(obj)
    )


def _has_templated_webhook_id(obj: Any) -> bool:
    return any(
        marker in text for text in _webhook_ids(obj) for marker in _TEMPLATE_MARKERS
    )


def _strings(value: Any) -> set[str]:
    """Every string in a JSON-shaped value."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return set().union(*map(_strings, value))
    return set()


def _render_key(path: str, blueprint_input: dict[str, Any]) -> str:
    return json.dumps([path, blueprint_input], sort_keys=True, default=str)


def _is_not_found(err: ToolError) -> bool:
    try:
        code = json.loads(str(err))["error"]["code"]
    except ValueError, KeyError, TypeError:
        return False
    return bool(code == ErrorCode.RESOURCE_NOT_FOUND.value)


async def _rendered_webhook_ids(
    client: Any, path: str, blueprint_input: dict[str, Any]
) -> set[str] | str:
    """The webhook ids Core renders the blueprint's inputs into, or why they
    cannot be told from the other inputs.

    A config does not say which domain its blueprint belongs to, and the same
    path can name a blueprint in each. So a domain that has the blueprint and
    cannot render it is a failure, whatever another domain renders.
    """
    # Local imports: the tools package imports this module's package first.
    from .tools.blueprint_substitute import substitute_blueprint
    from .tools.helpers import extract_tool_error_message

    ids: set[str] = set()
    absent: list[str] = []
    failed: list[str] = []
    for domain in _BLUEPRINT_DOMAINS:
        try:
            rendered = await substitute_blueprint(client, domain, path, blueprint_input)
        except ToolError as err:
            reasons = absent if _is_not_found(err) else failed
            reasons.append(f"{domain}: {extract_tool_error_message(err)}")
        except Exception:
            logger.exception("Rendering blueprint %s for redaction failed", path)
            failed.append(f"{domain}: Home Assistant did not answer")
        else:
            found = _webhook_ids(rendered)
            # Core renders a template in a webhook id only when it attaches the
            # trigger, so an id that is no input value hides the input it uses.
            # An id that is not text (a number input) is matched to no input.
            # A template can also be an input's own value, so its markers count
            # whether or not the text matches an input.
            if (
                found - _strings(blueprint_input)
                or _has_non_text_webhook_id(rendered)
                or any(marker in text for text in found for marker in _TEMPLATE_MARKERS)
            ):
                failed.append(
                    f"{domain}: a webhook id is not a text input as it stands"
                )
            ids |= found
    if failed or len(absent) == len(_BLUEPRINT_DOMAINS):
        return "; ".join(failed or absent)
    return ids


def _redact_values(value: Any, only: set[str] | None) -> tuple[Any, bool]:
    """``value`` with its strings in ``only`` replaced, and whether any was.

    ``only`` None withholds every value: a number or a boolean too, since a
    template can build a webhook id from one.
    """
    if isinstance(value, dict):
        pairs = {key: _redact_values(item, only) for key, item in value.items()}
        return (
            {key: item for key, (item, _) in pairs.items()},
            any(hit for _, hit in pairs.values()),
        )
    if isinstance(value, list):
        items = [_redact_values(item, only) for item in value]
        return [item for item, _ in items], any(hit for _, hit in items)
    if value is None or value == "" or is_sentinel(value):
        return value, False
    if only is None or (isinstance(value, str) and value in only):
        return sentinel_for(value), True
    return value, False


class ConfigCredentialRedactor:
    """Redacts the config credentials of one tool response, or only the backup
    encryption key while ``redact_secrets`` is off.

    A blueprint config is rendered once however often the response holds it.
    ``changed`` says whether anything was replaced.
    """

    def __init__(self, get_client: Callable[[], Any]) -> None:
        self._get_client = get_client
        self._rendered: dict[str, set[str] | str] = {}
        self.changed = False

    async def redact(self, obj: Any) -> Any:
        """Copy of ``obj`` with its config credentials sentinel-replaced.

        A top-level ``warnings`` entry names each blueprint whose inputs were
        withheld because its render did not show which are webhook ids.
        """
        if not redaction_enabled():
            return self._only_backup_key(obj)
        for node in _dicts(obj):
            reference = _blueprint_reference(node)
            if reference is not None:
                key = _render_key(*reference)
                if key not in self._rendered:
                    self._rendered[key] = await _rendered_webhook_ids(
                        self._get_client(), *reference
                    )
        warnings: list[str] = []
        out = self._replace(obj, _webhook_ids(obj), warnings)
        if warnings and isinstance(out, dict):
            existing = out.get("warnings")
            out["warnings"] = [
                *(existing if isinstance(existing, list) else []),
                *warnings,
            ]
        return out

    def _replace(self, obj: Any, ids: set[str], warnings: list[str]) -> Any:
        if isinstance(obj, list):
            return [self._replace(item, ids, warnings) for item in obj]
        if not isinstance(obj, dict):
            return obj
        out = {key: self._replace(value, ids, warnings) for key, value in obj.items()}
        if _is_webhook_trigger(obj) or _is_registered_webhook(obj):
            self._set(out, "webhook_id")
        if _is_webhook_id_patch(obj):
            self._set(out, "value")
        self._codes(obj, out)
        if _is_cloudhooks(obj.get("cloudhooks")):
            self._set(out, "cloudhooks")
        self._variables(obj, out, warnings)
        self._backup_key(out)
        reference = _blueprint_reference(obj)
        if reference is not None:
            out["use_blueprint"]["input"] = self._inputs(
                reference[0],
                out["use_blueprint"]["input"],
                self._rendered[_render_key(*reference)],
                ids,
                warnings,
            )
        return out

    def _only_backup_key(self, obj: Any) -> Any:
        if isinstance(obj, list):
            return [self._only_backup_key(item) for item in obj]
        if not isinstance(obj, dict):
            return obj
        out = {key: self._only_backup_key(value) for key, value in obj.items()}
        self._backup_key(out)
        return out

    def _backup_key(self, out: dict[str, Any]) -> None:
        backup = out.get("create_backup")
        if not isinstance(backup, dict):
            return
        key = backup.get("password")
        # A nested tool call's answer had it hidden on its own way out.
        if key and not is_sentinel(key):
            harvest_secret_strings(key)
            backup["password"] = HIDDEN_BACKUP_KEY
            self.changed = True

    def _variables(
        self, obj: dict[str, Any], out: dict[str, Any], warnings: list[str]
    ) -> None:
        """Withhold the variables a template builds a webhook id from.

        Core renders a templated id from the config's ``trigger_variables``
        when it attaches the trigger, so they hold the id. A run's trigger
        step lists them among its ``changed_variables``, beside the rendered id.
        """
        variables = out.get("trigger_variables")
        if isinstance(variables, dict) and _has_templated_webhook_id(obj):
            out["trigger_variables"], hit = _redact_values(variables, None)
            warning = (
                "redact_secrets: a template builds a webhook id from the trigger "
                "variables, so the trigger variables were redacted"
            )
            if hit and warning not in warnings:
                warnings.append(warning)
            self.changed = self.changed or hit
        step = obj.get("changed_variables")
        trigger = step.get("trigger") if isinstance(step, dict) else None
        if isinstance(trigger, dict) and _is_webhook_trigger(trigger):
            fired = {trigger["webhook_id"]} - {None}
            out["changed_variables"], hit = _redact_values(
                out["changed_variables"], {str(value) for value in fired}
            )
            self.changed = self.changed or hit

    def _codes(self, obj: dict[str, Any], out: dict[str, Any]) -> None:
        """A lock's or alarm panel's code where Core keeps it, under a domain of
        an entity's options, and in a JSON-Patch op that puts it back."""
        patch = _options_patch(obj)
        if patch is not None:
            if patch["code"]:
                self._set(out, "value")
            else:
                self._domain_code(out["value"])
        if "entity_id" in obj:
            for key in _OPTIONS_KEYS:
                self._option_codes(out.get(key))

    def _option_codes(self, options: Any) -> None:
        if isinstance(options, dict):
            for domain_options in options.values():
                self._domain_code(domain_options)

    def _domain_code(self, domain_options: Any) -> None:
        if isinstance(domain_options, dict) and _DEFAULT_CODE in domain_options:
            self._set(domain_options, _DEFAULT_CODE)

    def _set(self, node: dict[str, Any], key: str) -> None:
        replaced = sentinel_replacement(node[key])
        self.changed = self.changed or replaced != node[key]
        node[key] = replaced

    def _inputs(
        self,
        path: str,
        blueprint_input: Any,
        rendered: set[str] | str,
        ids: set[str],
        warnings: list[str],
    ) -> Any:
        """The inputs with those that become a webhook id replaced."""
        only = ids | rendered if isinstance(rendered, set) else None
        redacted, hit = _redact_values(blueprint_input, only)
        self.changed = self.changed or hit
        if only is None and hit:
            warning = (
                f"redact_secrets: blueprint '{path}' does not show which inputs "
                f"are webhook ids ({rendered}), so the input values of the config "
                "built from it were redacted"
            )
            if warning not in warnings:
                warnings.append(warning)
        return redacted


def _blueprint_input_ops(patch: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ops whose value can hold a webhook id without a trigger around it: on
    a blueprint input, the whole ``use_blueprint`` object, or the trigger
    variables a template reads the id from."""
    return [
        op
        for op in patch
        if "value" in op
        and (
            op.get("path") == "/use_blueprint"
            or str(op.get("path")).startswith(
                ("/use_blueprint/input", "/trigger_variables")
            )
        )
    ]


async def _patched_webhook_ids(
    client: Any, read_configs: Callable[[], Awaitable[Iterable[Any]]]
) -> tuple[set[str] | None, list[str]]:
    """The webhook ids the configs' blueprints render, or None and why not."""
    try:
        configs = list(await read_configs())
    except Exception:
        logger.exception("Reading the configs to redact a backup diff failed")
        return None, ["the backed-up and live configs could not be read"]
    ids: set[str] = set()
    reasons: list[str] = []
    for config in configs:
        reason = await _unclassified(client, config, ids)
        # The backup and the live config usually name the same blueprint.
        if reason and reason not in reasons:
            reasons.append(reason)
    return (None if reasons else ids), reasons


async def _unclassified(client: Any, config: Any, ids: set[str]) -> str | None:
    """Why ``config`` does not show which of its values are webhook ids, or
    None after adding the ids its blueprint renders to ``ids``."""
    if _has_templated_webhook_id(config):
        return "a template builds a webhook id from the trigger variables"
    reference = _blueprint_reference(config) if isinstance(config, dict) else None
    if reference is None:
        return None
    rendered = await _rendered_webhook_ids(client, *reference)
    if isinstance(rendered, str):
        return (
            f"blueprint '{reference[0]}' does not show which inputs are webhook "
            f"ids ({rendered})"
        )
    ids |= rendered
    return None


async def redact_blueprint_input_patches(
    client: Any,
    patch: list[dict[str, Any]],
    read_configs: Callable[[], Awaitable[Iterable[Any]]],
) -> list[str]:
    """Redact, in an edit backup's JSON-Patch, the blueprint inputs that are webhook ids.

    An op on ``/use_blueprint/input/<name>`` or ``/trigger_variables/<name>``
    carries the value alone, so the backed-up and the live config
    (``read_configs``) say which blueprint to render and whether a template
    builds the id. They are read only for a patch that has such an op, and only while
    the flag is on. Returns the warnings for inputs that were all withheld
    because a blueprint's render did not show which are webhook ids, or the
    configs could not be read.
    """
    ops = _blueprint_input_ops(patch)
    if not ops or not redaction_enabled():
        return []
    only, reasons = await _patched_webhook_ids(client, read_configs)
    hit = False
    for op in ops:
        whole = op["path"] == "/use_blueprint" and isinstance(op["value"], dict)
        # The blueprint's path stays readable; only its inputs can be an id.
        holder, key = (op["value"], "input") if whole else (op, "value")
        if key in holder:
            holder[key], changed = _redact_values(holder[key], only)
            hit = hit or changed
    if only is None and hit:
        return [
            (
                f"redact_secrets: {'; '.join(reasons)}, so the changed blueprint "
                "inputs and trigger variables were redacted"
            )
        ]
    return []
