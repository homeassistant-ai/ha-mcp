"""Schema-driven secret redaction behind the ``redact_secrets`` flag (#2157).

When ``Settings.redact_secrets`` is on (``redact_secrets`` addon option,
``REDACT_SECRETS`` env var, or the Server Settings web-UI toggle), four
surfaces stop returning operator secrets verbatim:

1. **Add-on options** (``ha_get_app`` detail form): every ``options`` value
   whose Supervisor-serialized ``schema`` entry carries ``format: "password"``
   is replaced with a set/empty sentinel. The schema is authoritative — keys
   without a schema entry are never touched, and option names are never guessed
   at. The only name-based match is the operator's own
   ``redact_app_option_keys`` list; listed options and PEM private-key values
   are treated as password fields. ``ha_manage_app``'s 401 and 403 errors hold
   no option but ``leave_front_door_open``, with the flag off too.
   The options Supervisor prints when it refuses them are replaced as a whole,
   in the response of any tool. What ``ha_call_service`` reads through
   ``supervisor/api``, such as an options check, keeps them.
2. **Integration options**: an integration's forms mark the password fields.
   ``ha_get_integration`` opens no flow (#2987) and reads the forms the
   integration declares; which values it also replaces when a form cannot be
   read that way is in :mod:`ha_mcp.tools.integration_schema`.
   The radio entries in ``ha_manage_radio`` and ``ha_get_system_health``
   follow the same rule.
   ``ha_set_integration`` opens the form; the values it shows in fields Core
   marks as secret (its ``secret`` flag or a password text selector) are
   replaced the same way.
3. **Credentials in Home Assistant's own configs** (#3293, #3298): a webhook
   trigger's ``webhook_id``, the automatic-backup settings'
   ``create_backup.password`` and a ``default_code`` under any domain of an
   entity's options (a lock's or alarm panel's code), in the structured
   content of any tool response and in a tool error's JSON. The config's own
   shape names the field, not a schema; see :mod:`ha_mcp.redaction_configs`.
4. **Every other tool response**: the secret values seen while serving 1 and
   2, and the backup key of 3, are remembered in a process-local known-secrets set, and
   :class:`RedactSecretsMiddleware` (registered just outside the
   entity-visibility outbound scan, which stays innermost) scrubs any
   occurrence in any tool response or tool error to ``<redacted>``.
5. **Fields the operator lists** (#3498): a name in
   ``redact_app_option_keys`` without a scope also names a field of any tool
   response, and ``<entity_id>:<name>`` a field of that entity's record. Only
   that field's value is replaced; the value is not looked for elsewhere,
   and a field inside text (a YAML file's content) is not matched.
6. **Text the operator lists a pattern for** (#3567): ``://*@`` hides what the
   ``*`` stands for in any text; see :mod:`ha_mcp.redaction_patterns`.

The set/empty sentinel split keeps the genuinely useful diagnostic — "is
this credential configured at all?" — answerable without disclosing the
value. ``ha_manage_app``, the automation and script writes, the
``options`` of ``ha_set_entity``, the raw WebSocket routes and the config-entry flow writes reject
submitted values that are (or contain) a sentinel, the middleware refuses
them in any write tool's arguments while 5 or 6 applies,
and the flow writes also
reject the component's ``**redacted**`` placeholder — unconditionally, not
only while the flag is on — so a redacted marker can never be round-tripped
into a live config (add-on writes still merge from the real, unredacted
current options server-side).

With the flag off (the default) tool output is passed through unchanged but for
the backup key of 3, which no agent needs (#3573). The sentinel write guards stay
active either way.
"""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any

from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)
from ha_mcp._vendor.fastmcp.tools.base import default_serializer

from .config import get_global_settings
from .error_wording import (
    QUOTED_REFUSED_OPTIONS,
    REFUSED_MAPPING,
    quotes_refused_options,
)
from .errors import ErrorCode, create_error_response
from .redaction_patterns import hide_listed_patterns, listed_items

# Sentinels emitted in place of secret values. SET/EMPTY preserve the
# "configured at all?" diagnostic on schema-redacted surfaces; KNOWN marks a
# known-value scrub hit inside arbitrary tool output.
REDACTED_SET = "<redacted: set>"
REDACTED_EMPTY = "<redacted: empty>"
# In a refusal: names what is hidden, so it is not read as the one refused value.
REDACTED_OPTIONS = "<redacted: the app's options>"
REDACTED_KNOWN = "<redacted>"
# Hidden with the flag off too, so it does not read as the flag's work (#3573).
HIDDEN_BACKUP_KEY = "<view in settings>"

_SENTINELS = {REDACTED_SET, REDACTED_EMPTY, REDACTED_KNOWN, REDACTED_OPTIONS}
_SENTINELS |= {HIDDEN_BACKUP_KEY}

# Values shorter than this are never registered for the known-value text
# scrub: substring-replacing a tiny fragment (think a 4-char PIN that also
# appears as a port number or entity-id fragment) would corrupt unrelated
# output far more often than it would protect anything.
_MIN_KNOWN_SECRET_LEN = 6

# An add-on schema can legitimately omit ``format: password`` for a deploy
# key. The PEM envelope itself is unambiguous enough to protect without
# falling back to name-based secret guessing.
_PEM_PRIVATE_KEY_MARKER = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
)

_known_secrets: set[str] = set()
_known_secrets_lock = threading.Lock()


def redaction_enabled() -> bool:
    """Live per-request read of the ``redact_secrets`` flag."""
    return bool(get_global_settings().redact_secrets)


def sentinel_for(value: Any) -> str:
    """SET/EMPTY sentinel preserving the "configured at all?" diagnostic."""
    if value is None or value in ("", []):
        return REDACTED_EMPTY
    return REDACTED_SET


def is_sentinel(value: Any) -> bool:
    """True when ``value`` is exactly one of the redaction sentinels."""
    return isinstance(value, str) and value in _SENTINELS


def carries_sentinel(value: Any) -> bool:
    """True when ``value`` is or CONTAINS a redaction sentinel.

    The known-value scrub can rewrite a secret embedded in a larger unmarked
    string (``postgres://u:<redacted>@db``); a caller resubmitting that
    corrupted value must be rejected just like an exact sentinel.
    """
    return isinstance(value, str) and any(s in value for s in _SENTINELS)


def harvest_secret_strings(value: Any) -> None:
    """Register a password-marked value (scalar or ``multiple`` list)."""
    if isinstance(value, str) and value:
        register_known_secret_values([value])
    elif isinstance(value, list):
        register_known_secret_values(
            [item for item in value if isinstance(item, str) and item]
        )


def sentinel_replacement(value: Any) -> Any:
    """Sentinel(s) for a password-marked value, keeping list container shape."""
    if isinstance(value, list):
        return [item if is_sentinel(item) else sentinel_for(item) for item in value]
    return value if is_sentinel(value) else sentinel_for(value)


def contains_pem_private_key(value: Any) -> bool:
    """Whether an option value or list of lines contains a PEM private key."""
    if isinstance(value, str):
        return bool(_PEM_PRIVATE_KEY_MARKER.search(value))
    return isinstance(value, list) and any(
        isinstance(item, str) and _PEM_PRIVATE_KEY_MARKER.search(item) for item in value
    )


def known_values_for_option_item(value: Any) -> set[str]:
    """Return a string option item plus PEM lines needed by log scrubbing."""
    if not isinstance(value, str) or not value:
        return set()
    values = {value}
    if contains_pem_private_key(value):
        # Supervisor log reads split multiline option values before the
        # middleware can scrub them, so retain every line as well.
        values.update(line for line in value.splitlines() if line)
    return values


# ---------------------------------------------------------------------------
# Surface 1: Supervisor add-on options + schema
# ---------------------------------------------------------------------------

# Supervisor serializes an add-on ``schema`` as a list of ``{name, type, ...}``
# field descriptors; a nested option group is an entry whose own ``schema``
# key holds another such list, and a password leaf carries
# ``format: "password"`` (e.g. ``{"name": "github_pat", "type": "string",
# "format": "password"}``).


def _iter_schema_entries(schema: Any) -> Iterable[dict[str, Any]]:
    if not isinstance(schema, list):
        return
    for entry in schema:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            yield entry


def _listed_entries() -> list[tuple[str, str]]:
    """``(scope, name)`` pairs from ``redact_app_option_keys`` (#2843).

    Entries are separated by commas or newlines. ``name`` (scope ``""``)
    applies to every app and to any tool response, ``app:<name>`` to every app
    only, ``<slug>:<name>`` to one app, and ``<entity_id>:<name>`` to that
    entity's record (:class:`_ListedFields`).
    """
    entries: list[tuple[str, str]] = []
    for entry in listed_items()[0]:
        scope, _sep, name = (part.strip() for part in entry.rpartition(":"))
        if name:
            entries.append((scope, name))
    return entries


def _scope_matches(scope: str, slug: str) -> bool:
    # A store app's slug carries its repository's prefix (``cebe7a76_...``,
    # ``core_...``), which the app's own docs and repository leave out, so
    # the unprefixed slug names the app too.
    return scope == slug or scope == slug.partition("_")[2]


def _operator_listed_option_keys(slug: str) -> frozenset[str]:
    return frozenset(
        name
        for scope, name in _listed_entries()
        if scope in ("", "app") or _scope_matches(scope, slug)
    )


# Names the entity of a projected record that left ``entity_id`` out, from the
# projection to the middleware, which drops it.
_ENTITY_MARK = "_redact_entity_id"


class _ListedFields:
    """The listed names that also name a field of a tool response.

    A name without a scope applies to every response. ``<entity_id>:<name>``
    applies to everything inside a record that names the entity (its
    ``entity_id`` key) or under a key that is the entity id; a response that
    holds the field in another shape keeps it.
    """

    def __init__(self) -> None:
        self.everywhere: frozenset[str] = frozenset()
        self.by_entity: dict[str, frozenset[str]] = {}
        for scope, name in _listed_entries():
            if not scope:
                self.everywhere |= {name}
            elif "." in scope:
                self.by_entity[scope] = self.by_entity.get(scope, frozenset()) | {name}

    def __bool__(self) -> bool:
        return bool(self.everywhere or self.by_entity)

    def _names_for(self, entity_id: Any, inherited: frozenset[str]) -> frozenset[str]:
        if not isinstance(entity_id, str):
            return inherited
        return inherited | self.by_entity.get(entity_id, frozenset())

    def redact(self, obj: Any, names: frozenset[str] | None = None) -> tuple[Any, bool]:
        """Copy of ``obj`` with each listed field's value replaced by a sentinel,
        and whether any was. A group keeps its shape around its values. The value
        itself is not looked for elsewhere."""
        names = self.everywhere if names is None else names
        if isinstance(obj, list):
            items = [self.redact(item, names) for item in obj]
            return [item for item, _ in items], any(hit for _, hit in items)
        if not isinstance(obj, dict):
            return obj, False
        names = self._names_for(obj.get("entity_id", obj.get(_ENTITY_MARK)), names)
        out: dict[Any, Any] = {}
        changed = False
        for key, value in obj.items():
            if key == _ENTITY_MARK:
                changed = True
            elif key in names:
                out[key] = _redact_stored(value, frozenset(), True)
                changed = changed or out[key] != value
            else:
                inner = self._names_for(key if key in self.by_entity else None, names)
                out[key], hit = self.redact(value, inner)
                changed = changed or hit
        return out, changed


def mark_listed_entity(
    record: dict[str, Any], projected: dict[str, Any]
) -> dict[str, Any]:
    """``projected`` with the entity it came from marked for the middleware, when
    fields are listed for that entity and the projection left ``entity_id`` out."""
    entity_id = record.get("entity_id")
    if (
        not projected
        or "entity_id" in projected
        or not isinstance(entity_id, str)
        or not redaction_enabled()
        or entity_id not in _ListedFields().by_entity
    ):
        return projected
    return {**projected, _ENTITY_MARK: entity_id}


def _schema_names(schema: Any) -> set[str]:
    names: set[str] = set()
    for entry in _iter_schema_entries(schema):
        names.add(entry["name"])
        names |= _schema_names(entry.get("schema"))
    return names


def _option_names(options: Any) -> set[str]:
    names: set[str] = set()
    items = options if isinstance(options, list) else [options]
    for item in items:
        if isinstance(item, dict):
            for name, value in item.items():
                names.add(name)
                names |= _option_names(value)
    return names


def _is_secret_option(
    entry: dict[str, Any], value: Any, listed: frozenset[str]
) -> bool:
    return (
        entry.get("format") == "password"
        or entry["name"] in listed
        or contains_pem_private_key(value)
    )


def redact_addon_info(addon: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Redacted copy of a Supervisor ``/addons/<slug>/info`` result, and warnings.

    Registers the app's secret values for the known-value scrub. Without a
    readable schema the password fields cannot be told apart, so every option
    value is redacted, like the integration surface does.
    """
    options = addon.get("options")
    schema = addon.get("schema")
    if not isinstance(options, dict) or not options:
        return addon, []
    if addon.get("installed") is False:
        # The defaults from the app's published configuration; none is saved.
        return addon, []
    slug = addon["slug"]
    listed = _operator_listed_option_keys(slug)
    if not isinstance(schema, list) or not schema:
        # Every value is masked here, but only listed ones are known secrets
        # worth scrubbing from other responses.
        register_known_secret_values(_collect_stored(options, listed, False))
        redacted = {key: sentinel_replacement(value) for key, value in options.items()}
        return {**addon, "options": redacted}, [
            (
                f"redact_secrets: no options schema readable for '{slug}' — "
                "every option value was redacted conservatively (the "
                "password fields cannot be told apart without the schema)"
            )
        ]
    register_known_secret_values(_collect_addon_secret_values(options, schema, listed))
    unknown = sorted(
        {
            name
            for scope, name in _listed_entries()
            if scope and _scope_matches(scope, slug)
        }
        - _schema_names(schema)
        - _option_names(options)
    )
    warnings = (
        [
            (
                f"redact_app_option_keys names {', '.join(unknown)} for '{slug}', "
                "but this app has no such option, so nothing was redacted for them"
            )
        ]
        if unknown
        else []
    )
    redacted = _redact_addon_options(options, schema, listed)
    return {**addon, "options": redacted}, warnings


def redact_refused_options(text: str) -> str:
    """``text``, Supervisor's refusal of an app's options, without the options.

    The secret ones are among them, and the known-value scrub misses one that
    is short, not seen before or cut off by the message's length limit. The
    reason in front of them stays; for a device option it can quote the value.
    """
    if not redaction_enabled():
        return text
    return REFUSED_MAPPING.sub(REDACTED_OPTIONS, text)


def _hide_quoted_options(text: str, secrets: Sequence[str]) -> str:
    """``text`` without the options in each refusal of them that it quotes.

    Core passes such a refusal on, in a service error or its log, without
    Supervisor's key. JSON text is parsed first: the options end with their
    string, not with the line.
    """
    if not quotes_refused_options(text):
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return QUOTED_REFUSED_OPTIONS.sub(rf"\1{REDACTED_OPTIONS}", text)
    return json.dumps(scrub_obj(parsed, secrets), indent=2, ensure_ascii=False)


def _redact_addon_options(
    options: Any, schema: Any, listed: frozenset[str], whole: bool = False
) -> Any:
    """Copy of ``options`` with secret values sentinel-replaced.

    A value is secret when its schema entry carries ``format: password``, its
    name (or the name of a group containing it) is in ``listed`` (the names
    ``redact_app_option_keys`` lists for the app), or it holds a PEM private key. Listed names
    are also redacted in values Supervisor kept after an app update dropped
    the option or changed it between a group and a plain field, keeping the
    stored shape around them. Walks nested option groups recursively (a
    group's value may be a dict or, with ``multiple``, a list of dicts).
    Other keys without a schema entry pass through untouched. Non-dict
    ``options`` are returned as-is.

    ``whole``: the options sit inside a listed group, so all are secret.
    """
    if not isinstance(options, dict):
        return options
    out = dict(options)
    known: set[str] = set()
    for entry in _iter_schema_entries(schema):
        name = entry["name"]
        known.add(name)
        if name not in out:
            continue
        value = out[name]
        nested = entry.get("schema")
        secret = whole or name in listed
        # A manual app update can turn a field into a group or back without
        # Supervisor converting the stored value, so a mismatched value is
        # walked like a stored option the schema no longer describes.
        if isinstance(nested, list):
            out[name] = _redact_group(value, nested, listed, secret)
        elif secret or _is_secret_option(entry, value, listed):
            # multiple: true passwords are a list — sentinel_replacement
            # keeps the container shape so the option's type survives.
            out[name] = sentinel_replacement(value)
        elif isinstance(value, (dict, list)):
            out[name] = _redact_stored(value, listed, False)
    for name in out.keys() - known:
        out[name] = _redact_stored(out[name], listed, whole or name in listed)
    return out


def _redact_group(
    value: Any, schema: list[Any], listed: frozenset[str], secret: bool
) -> Any:
    if isinstance(value, dict):
        return _redact_addon_options(value, schema, listed, secret)
    if isinstance(value, list):
        return [
            _redact_addon_options(item, schema, listed, secret)
            if isinstance(item, dict)
            else _redact_stored(item, listed, secret)
            for item in value
        ]
    return value if value is None else _redact_stored(value, listed, secret)


def _redact_stored(value: Any, listed: frozenset[str], secret: bool) -> Any:
    """Redact a stored option the schema no longer describes.

    Supervisor keeps an option's saved value after an app update drops it
    from the schema or changes its type, so a listed secret can outlive its
    schema entry. Only the listed names can be matched here; the shape is
    kept.
    """
    if isinstance(value, dict):
        return {
            key: _redact_stored(item, listed, secret or key in listed)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_stored(item, listed, secret) for item in value]
    return sentinel_replacement(value) if secret else value


def collect_addon_secret_values(options: Any, schema: Any, slug: str) -> set[str]:
    """Live secret option values (see ``_redact_addon_options``), for the scrub."""
    return _collect_addon_secret_values(
        options, schema, _operator_listed_option_keys(slug)
    )


def _collect_addon_secret_values(
    options: Any, schema: Any, listed: frozenset[str], whole: bool = False
) -> set[str]:
    values: set[str] = set()
    if not isinstance(options, dict):
        return values
    known: set[str] = set()
    for entry in _iter_schema_entries(schema):
        name = entry["name"]
        known.add(name)
        value = options.get(name)
        nested = entry.get("schema")
        secret = whole or name in listed
        if isinstance(nested, list):
            items = value if isinstance(value, list) else [value]
            for item in items:
                if isinstance(item, dict):
                    values |= _collect_addon_secret_values(item, nested, listed, secret)
                else:
                    values |= _collect_stored(item, listed, secret)
            continue
        values |= _collect_stored(
            value, listed, secret or _is_secret_option(entry, value, listed)
        )
    for name in options.keys() - known:
        values |= _collect_stored(options[name], listed, whole or name in listed)
    return values


def _collect_stored(value: Any, listed: frozenset[str], secret: bool) -> set[str]:
    """Known-value strings of a stored option (see ``_redact_stored``)."""
    if isinstance(value, dict):
        values: set[str] = set()
        for key, item in value.items():
            values |= _collect_stored(item, listed, secret or key in listed)
        return values
    if isinstance(value, list):
        return set().union(*(_collect_stored(item, listed, secret) for item in value))
    return known_values_for_option_item(value) if secret else set()


def sentinel_option_keys(options: Any) -> list[str]:
    """Dotted paths of submitted values that carry a redaction sentinel.

    The write guards use it to reject round-tripping a redacted read back
    into a live config: app options, automation and script configs, raw
    WebSocket command data, and the entity registry options ha_set_entity
    writes.
    """
    return _matching_option_keys(options, carries_sentinel)


#: What the ha_mcp_tools component writes over an option value equal to a
#: ``secrets.yaml`` entry. Like a sentinel, it is no usable value to write.
_COMPONENT_REDACTED = "**redacted**"


def _is_placeholder(value: Any) -> bool:
    return carries_sentinel(value) or value == _COMPONENT_REDACTED


def placeholder_option_keys(options: Any) -> list[str]:
    """Dotted paths of option values that are a redaction sentinel or the
    component's ``**redacted**`` scrub.

    For config-entry options, which the component may have served.
    """
    return _matching_option_keys(options, _is_placeholder)


def _matching_option_keys(
    options: Any, match: Callable[[Any], bool], prefix: str = ""
) -> list[str]:
    """Dotted paths of the values in an options dict that ``match`` accepts."""
    keys: list[str] = []
    if not isinstance(options, dict):
        return keys
    for name, value in options.items():
        path = f"{prefix}.{name}" if prefix else str(name)
        _collect_matching_paths(value, path, keys, match)
    return keys


def _collect_matching_paths(
    value: Any, path: str, keys: list[str], match: Callable[[Any], bool]
) -> None:
    """Append ``path`` (or deeper paths) for every value ``match`` accepts.

    Recurses through dicts AND lists at any nesting depth so a marker at
    e.g. ``opt[0][0]`` cannot slip past the write guard.
    """
    if match(value):
        keys.append(path)
    elif isinstance(value, dict):
        keys.extend(_matching_option_keys(value, match, path))
    elif isinstance(value, (list, tuple)):
        # A tuple too: python_transform may return one, sent on as a JSON array.
        for idx, item in enumerate(value):
            _collect_matching_paths(item, f"{path}[{idx}]", keys, match)


# ---------------------------------------------------------------------------
# Surface 2: options-flow schema (config entries)
# ---------------------------------------------------------------------------


def is_password_flow_field(field: dict[str, Any]) -> bool:
    """True when a serialized flow field is marked as a password input.

    Three markers count: ``secret: true`` on the field (a
    ``probatio.Secret`` key, Home Assistant 2026.11 and later), a text
    selector with ``type: "password"`` (``TextSelectorType.PASSWORD`` —
    serialized as ``{"selector": {"text": {"type": "password"}}}``), and a
    literal ``type: "password"``. Fields with no marker cannot be
    classified from metadata and pass through — the known-value scrub is
    the only remaining line for those.
    """
    if field.get("secret") is True:
        return True
    selector = field.get("selector")
    if isinstance(selector, dict):
        text = selector.get("text")
        if isinstance(text, dict) and text.get("type") == "password":
            return True
    return field.get("type") == "password"


def iter_flow_fields(data_schema: Any) -> Iterator[dict[str, Any]]:
    """Every field of a serialized form, those inside a section or an object
    selector too, and each choice of a choose selector under its field's name."""
    for field in data_schema or []:
        yield field
        yield from iter_flow_fields(field.get("schema"))
        selector = field.get("selector") or {}
        parts = (selector.get("object") or {}).get("fields") or {}
        yield from iter_flow_fields([{**part, "name": n} for n, part in parts.items()])
        choices = (selector.get("choose") or {}).get("choices") or {}
        yield from iter_flow_fields(
            [{**choice, "name": field.get("name")} for choice in choices.values()]
        )


def redact_password_values(value: Any, names: set[Any]) -> Any:
    """``value`` with the value of every key in ``names`` as a set/empty
    sentinel, at any depth: a flow may store a field elsewhere than in the
    section its form shows it in. Harvests a string or list of strings into the
    known-secrets set first; a mapping is replaced without being harvested."""
    if isinstance(value, list):
        return [redact_password_values(item, names) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[Any, Any] = {}
    for key, item in value.items():
        if key in names:
            harvest_secret_strings(item)
            out[key] = sentinel_replacement(item)
        else:
            out[key] = redact_password_values(item, names)
    return out


def redact_flow_value(field: dict[str, Any], value: Any) -> Any:
    """The ``value`` a form shows for ``field``, its passwords redacted."""
    name = field.get("name")
    names = {
        f.get("name") for f in iter_flow_fields([field]) if is_password_flow_field(f)
    }
    return redact_password_values({name: value}, names)[name]


def redact_flow_schema(data_schema: Any) -> Any:
    """Deep-copied flow schema with password-field current values redacted.

    HA injects the persisted option into each field's
    ``description.suggested_value`` (and static defaults into ``default`` /
    ``value``), so a schema handed back to a caller (a describe's fields, a
    form-error response) would carry the live secret.
    Harvests each replaced value into the known-secrets set first.
    """
    if not isinstance(data_schema, list):
        return data_schema
    schema = copy.deepcopy(data_schema)
    _redact_flow_schema_in_place(schema)
    return schema


def _redact_flow_schema_in_place(data_schema: Iterable[Any]) -> None:
    for field in data_schema:
        if not isinstance(field, dict):
            continue
        nested = field.get("schema")
        if isinstance(nested, list):
            _redact_flow_schema_in_place(nested)
        # A field of an object selector can have a default of its own, also where
        # the object is one choice of a choose selector.
        selector = field.get("selector") or {}
        parts = (selector.get("object") or {}).get("fields") or {}
        choices = (selector.get("choose") or {}).get("choices") or {}
        _redact_flow_schema_in_place([*parts.values(), *choices.values()])
        description = field.get("description")
        if isinstance(description, dict) and "suggested_value" in description:
            description["suggested_value"] = redact_flow_value(
                field, description["suggested_value"]
            )
        # Core's formatter lifts ``suggested_value`` to the field itself.
        for key in ("default", "value", "suggested_value"):
            if key in field and field[key] is not None:
                field[key] = redact_flow_value(field, field[key])


# ---------------------------------------------------------------------------
# Surface 4: known-value scrub across all tool responses
# ---------------------------------------------------------------------------


def register_known_secret_values(values: Iterable[str]) -> None:
    """Remember live secret values for the global response scrub.

    Values shorter than ``_MIN_KNOWN_SECRET_LEN`` are dropped (substring
    replacement of tiny fragments corrupts unrelated output). The set is
    process-local and fills as the server fetches the payloads that carry
    the secrets; it is only consulted while ``redact_secrets`` is on.
    """
    filtered = {
        v for v in values if isinstance(v, str) and len(v) >= _MIN_KNOWN_SECRET_LEN
    }
    if not filtered:
        return
    with _known_secrets_lock:
        _known_secrets.update(filtered)


def known_secret_values() -> tuple[str, ...]:
    """Snapshot of the registered secret values, ordered longest-first.

    The ordering is computed once per snapshot so ``scrub_obj`` does not
    re-sort for every string node of a large structured payload.
    """
    with _known_secrets_lock:
        return tuple(sorted(_known_secrets, key=len, reverse=True))


def clear_known_secret_values() -> None:
    """Test hook: empty the known-secrets set."""
    with _known_secrets_lock:
        _known_secrets.clear()


def scrub_text(text: str, secrets: Sequence[str]) -> str:
    """Replace every occurrence of each known secret with ``<redacted>``, after
    the app options in each refusal of them that ``text`` quotes, and hide what
    the operator's patterns match in the rest.

    ``secrets`` must be ordered longest-first (``known_secret_values``
    provides that) so a secret that is a substring of another cannot leave
    fragments behind.
    """
    text = _hide_quoted_options(text, secrets)
    text = hide_listed_patterns(
        text, secrets, REDACTED_KNOWN, lambda parsed: scrub_obj(parsed, secrets)
    )
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, REDACTED_KNOWN)
    return text


def with_serialized_variants(secrets: Sequence[str]) -> tuple[str, ...]:
    """Secrets plus their JSON-escaped forms, ordered longest-first.

    FastMCP serializes a dict response into its text content block, so a
    secret containing a quote, backslash, or newline appears there in its
    JSON-escaped form (``abc\\"def``) — a raw-value scrub would miss it.
    ToolError payloads are JSON strings with the same property. FastMCP keeps a
    non-ASCII character as it is, a ToolError payload escapes it.
    """
    variants = set(secrets)
    for secret in secrets:
        variants.add(json.dumps(secret)[1:-1])
        variants.add(json.dumps(secret, ensure_ascii=False)[1:-1])
    return tuple(sorted(variants, key=len, reverse=True))


def scrub_obj(obj: Any, secrets: Sequence[str]) -> Any:
    """Recursively scrub known secret values, and the app options in each
    refusal of them that a string quotes, from a JSON-shaped object.

    Dict keys are scrubbed too (a key can carry a secret); when two scrubbed
    keys collide, later ones get a deterministic ``#N`` suffix so no entry is
    silently dropped.
    """
    if isinstance(obj, str):
        return scrub_text(obj, secrets)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for key, value in obj.items():
            # Keys are scrubbed via scrub_text directly: a dict key is
            # always hashable, so a string is the only key shape that can
            # carry a secret.
            new_key = scrub_text(key, secrets) if isinstance(key, str) else key
            if isinstance(new_key, str) and new_key in out:
                suffix = 2
                while f"{new_key}#{suffix}" in out:
                    suffix += 1
                new_key = f"{new_key}#{suffix}"
            out[new_key] = scrub_obj(value, secrets)
        return out
    if isinstance(obj, list):
        return [scrub_obj(item, secrets) for item in obj]
    return obj


def scrub_known_secrets(text: str) -> str:
    """``text`` with every known secret value and every quoted refusal's options
    replaced, while the flag is on."""
    if not redaction_enabled():
        return text
    return scrub_text(text, with_serialized_variants(known_secret_values()))


def _redact_listed_fields_of(result: Any) -> None:
    """Redact the listed fields in a tool result's structured content and in
    each text block that holds JSON."""
    listed = _ListedFields()
    if not listed:
        return
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        result.structured_content, _ = listed.redact(structured)
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        redacted, changed = listed.redact(parsed)
        if changed:
            block.text = default_serializer(redacted)


def _json_text_parsed(arguments: dict[str, Any]) -> dict[str, Any]:
    """``arguments`` with each value that is JSON text parsed, as the tools read
    it: a placeholder a client escaped (``\\u003c``) only shows once decoded."""
    parsed = dict(arguments)
    for key, value in arguments.items():
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except ValueError:
                continue
            if isinstance(decoded, (dict, list)):
                parsed[key] = decoded
    return parsed


async def _refuse_redacted_arguments(context: MiddlewareContext) -> None:
    """Refuse a write whose arguments carry a redaction placeholder, while the
    operator lists a response field or a pattern, flag on or off.

    A listed field can be redacted in any tool's read, also of a tool without a
    guard of its own, and Home Assistant would store the placeholder that comes
    back over the value it stands for. With neither listed nothing changes.
    Read tools and the read actions of the mixed tools pass:
    ``ha_report_issue`` quotes tool responses.
    """
    arguments = context.message.arguments or {}
    if not (_ListedFields() or listed_items()[1]):
        return
    paths = sentinel_option_keys(arguments) or sentinel_option_keys(
        _json_text_parsed(arguments)
    )
    if not paths:
        return
    # Local imports: both modules import this one's package first.
    from .read_only import READ_ONLY_EXEMPT_TOOLS, is_read_safe
    from .tool_dispatch import CALL_PROXY_META_TOOLS
    from .tools.helpers import raise_tool_error

    if context.message.name in CALL_PROXY_META_TOOLS:
        # The proxy sends the inner call through this middleware again.
        return
    ctx = getattr(context, "fastmcp_context", None)
    tool = await ctx.fastmcp.get_tool(context.message.name) if ctx else None
    if tool is not None and is_read_safe(tool):
        return
    exemption = READ_ONLY_EXEMPT_TOOLS.get(context.message.name)
    if exemption is not None and exemption.blocked_write(arguments) is None:
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"arguments carry redaction placeholders at: {', '.join(paths)}. "
            "Home Assistant would store them over the real values.",
            suggestions=[
                (
                    "Send the real values. A tool with a partial update "
                    "(python_transform, patch or edits) can change only the others."
                )
            ],
        )
    )


class RedactSecretsMiddleware(Middleware):
    """Redact config credentials, and scrub known secret values and the app
    options a refusal of them quotes, in every tool response and tool error.

    Config credentials (:mod:`ha_mcp.redaction_configs`) are found in a
    response's structured content, in a text block that holds JSON, and in a
    tool error's JSON text.

    Registered immediately BEFORE the visibility outbound scan, which must
    stay innermost so it sees truly raw output (a secret value could embed a
    hidden entity id); since that middleware only refuses or passes through
    — never rewrites — this scrubber still sees the unmodified tool output.
    Consults the live flag per call; off, it replaces only the backup key.
    """

    def __init__(self, get_client: Callable[[], Any]) -> None:
        self._get_client = get_client

    async def on_call_tool(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        await _refuse_redacted_arguments(context)
        try:
            result = await call_next(context)
        except Exception as exc:
            # Not just ToolError: FastMCP forwards non-ToolError exception
            # text to clients too (mask_error_details is not enabled), so a
            # ValueError carrying a credential would leak through. Mutating
            # args preserves the exception type and traceback.
            if redaction_enabled():
                # A tool error's text is its error response as JSON.
                args = [await self._redact_error_arg(arg) for arg in exc.args]
                secrets = with_serialized_variants(known_secret_values())
                # scrub_obj covers non-string args too (dicts/lists a
                # library packed into the exception); non-JSON-shaped
                # args pass through unchanged.
                exc.args = tuple(scrub_obj(arg, secrets) for arg in args)
            raise
        await self._redact_config_credentials(result)
        if not redaction_enabled():
            return result
        _redact_listed_fields_of(result)
        secrets = with_serialized_variants(known_secret_values())
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if isinstance(text, str):
                scrubbed = scrub_text(text, secrets)
                if scrubbed != text:
                    block.text = scrubbed
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            result.structured_content = scrub_obj(structured, secrets)
        return result

    async def _redact_error_arg(self, arg: Any) -> Any:
        # Local import: redaction_configs imports this module.
        from .redaction_configs import ConfigCredentialRedactor

        if not isinstance(arg, str):
            return arg
        try:
            parsed = json.loads(arg)
        except ValueError:
            return arg
        redactor = ConfigCredentialRedactor(self._get_client)
        redacted = await redactor.redact(parsed)
        redacted, listed = _ListedFields().redact(redacted)
        if not (redactor.changed or listed):
            return arg
        return json.dumps(redacted, indent=2, default=str)

    async def _redact_config_credentials(self, result: Any) -> None:
        # Local import: redaction_configs imports this module.
        from .redaction_configs import ConfigCredentialRedactor

        redactor = ConfigCredentialRedactor(self._get_client)
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            result.structured_content = await redactor.redact(structured)
            if not redactor.changed:
                # The text block is this content serialized.
                return
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if not isinstance(text, str):
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            redactor.changed = False
            redacted = await redactor.redact(parsed)
            if redactor.changed:
                block.text = default_serializer(redacted)
