"""Evaluate a tool call against a Policy. Pure functions — no I/O, no state."""

import logging
import re
from collections.abc import Collection, Iterable, Iterator
from enum import StrEnum
from typing import Any, Literal

from ..renamed_tools import POLICY_RULES_NOT_REKEYED, RENAMED_TOOLS
from ..tools.coercion import loads_if_json_container_str
from ..tools.service_target import (
    TARGET_SCOPE_MEMBERS,
    TARGET_SELECTION_KEYS,
    has_template,
)
from .model import Policy, Predicate, Rule

logger = logging.getLogger(__name__)


class Verdict(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"


def normalize_stringified_containers(value: Any) -> Any:
    """Recursively parse JSON-encoded object/array strings into real containers.

    Some MCP client stacks (Claude Desktop stdio among them — see
    ``tools/coercion.py``'s ``JSON_STRING_COERCION``) pass model-emitted
    stringified objects through unrepaired, e.g. sending
    ``{"target": "{\\"area_id\\": \\"kitchen\\"}"}`` instead of a nested
    object. Pydantic's ``JSON_STRING_COERCION`` ``BeforeValidator`` repairs
    this, but only when the tool's own parameter validation runs — INSIDE
    ``call_next``, after policy evaluation. ``iter_path_values`` only
    descends into ``dict``/``list``, so a still-stringified value makes a
    predicate targeting a nested field (``args.target.area_id``,
    ``args.operations.*.entity_id``) silently yield nothing: no rule
    matches, and — for ``ha_call_service`` — ``args.get("target")`` is a
    string, which ``has_dynamic_service_targets`` reads as a static call,
    so the fail-safe cannot see inside it either.
    Applying the same repair here, once, before evaluation and hashing,
    closes that gap for both plain predicate rules and the fail-safe, and
    makes ``compute_args_hash`` key on the same logical value regardless of
    which wire shape the client sent.

    Malformed JSON that merely looks like a container is left as the raw
    string (not raised): policy evaluation is not the place to surface a
    JSON syntax error — the tool's own validation does that, with a
    properly attributed parameter name.

    Deeply-nested INPUT (real nested dicts/lists in the caller's own
    ``args`` -- NOT a stringified container decoding into deep nesting;
    ``loads_if_json_container_str`` already absorbs ``json.loads``'s own
    ``RecursionError``, so a still-stringified value can never reach this
    function's own recursion at all) can exceed the interpreter's
    recursion limit and raise ``RecursionError`` here. Unlike the
    malformed-JSON case, this is deliberately NOT swallowed: silently
    returning the unrepaired value would let this security gate evaluate
    (and hash) unnormalized args and, for a rule scoped to a nested
    target-inspectable field, silently ALLOW a call that should have
    required approval -- the identical "fail open on a degraded gate"
    mistake ``PolicyMiddleware.on_call_tool`` already refuses to make for
    a corrupt policy file. The caller (``on_call_tool``) is responsible
    for catching this and failing the call closed with a structured,
    logged error, matching that same precedent.
    """
    return _normalize_stringified_containers(value)


def _normalize_stringified_containers(value: Any) -> Any:
    """Unbounded recursive worker for ``normalize_stringified_containers``.

    Split out so the public function's ``RecursionError`` guard wraps a
    single top-level call instead of needing a try/except at every
    recursive frame.
    """
    if isinstance(value, str):
        try:
            return loads_if_json_container_str(value)
        except ValueError:
            return value
    if isinstance(value, dict):
        return {key: _normalize_stringified_containers(v) for key, v in value.items()}
    if isinstance(value, list):
        return [_normalize_stringified_containers(v) for v in value]
    return value


def _contains_scope_key(value: Any) -> bool:
    """Whether a target-shaped value carries a scope member Core expands."""
    if isinstance(value, dict):
        return any(
            key in TARGET_SCOPE_MEMBERS and item for key, item in value.items()
        ) or any(_contains_scope_key(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_scope_key(item) for item in value)
    return False


def _data_target_dynamic(data: Any) -> bool:
    """Whether target fields inside ``data`` can expand to other entities."""
    if not isinstance(data, dict):
        return False
    for key in TARGET_SELECTION_KEYS:
        value = data.get(key)
        if value is None:
            continue
        if key in TARGET_SCOPE_MEMBERS and value:
            return True
        if has_template(value):
            return True
    return False


def _selection_dynamic(selection: Any) -> bool:
    if isinstance(selection, dict):
        return _contains_scope_key(selection) or has_template(selection)
    return has_template(selection)


def _row_dynamic(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    return (
        _selection_dynamic(row.get("target"))
        or _data_target_dynamic(row.get("data"))
        or (isinstance(row.get("entity_id"), str) and has_template(row["entity_id"]))
    )


def _operations_dynamic(operations: Any) -> bool:
    return isinstance(operations, list) and any(_row_dynamic(row) for row in operations)


def has_dynamic_service_targets(name: str, args: dict[str, Any]) -> bool:
    """Return whether identical arguments can resolve to different targets later.

    Single source of truth for the "resolves later" predicate: both
    ``PolicyMiddleware`` (approval-sharing/remembering gates) and
    ``evaluate()`` below (the target fail-safe) must agree on which calls are
    dynamic.

    A ``ha_call_service`` call is dynamic when a scope member or a template
    can change its target: in ``target``, in the target fields inside
    ``data``, in a top-level ``entity_id`` template, or in any ``operations``
    row's own target, data target fields or template entity_id. A call that
    only names explicit entity IDs is exactly what the caller wrote.
    """
    if name != "ha_call_service":
        return False
    entity_id = args.get("entity_id")
    return bool(
        _selection_dynamic(args.get("target"))
        or _data_target_dynamic(args.get("data"))
        or (isinstance(entity_id, str) and has_template(entity_id))
        or _operations_dynamic(args.get("operations"))
    )


def _one_or_many(values: list[str]) -> str | list[str]:
    unique = list(dict.fromkeys(values))
    return unique[0] if len(unique) == 1 else unique


def _entity_values(value: Any) -> list[str]:
    """The raw entity ID strings in ``value`` for policy path matching.

    Surrounding whitespace and commas stay in the strings so allow-mode's
    strict matcher can reject values Home Assistant would split or strip.
    Non-strict matching splits them through ``_with_parts``.
    """
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str) and item]
    return []


def _collect_target_ids(entity_ids: list[str], block: Any) -> None:
    if isinstance(block, dict) and "entity_id" in block:
        entity_ids.extend(_entity_values(block["entity_id"]))


def _collect_row_args(
    domains: list[str],
    services: list[str],
    entity_ids: list[str],
    row: Any,
) -> None:
    if not isinstance(row, dict):
        return
    if isinstance(row.get("domain"), str):
        domains.append(row["domain"])
    if isinstance(row.get("service"), str):
        services.append(row["service"])
    entity_ids.extend(_entity_values(row.get("entity_id")))
    _collect_target_ids(entity_ids, row.get("target"))
    row_data = row.get("data")
    if isinstance(row_data, dict):
        entity_ids.extend(_entity_values(row_data.get("entity_id")))


def _effective_call_service_args(args: dict[str, Any]) -> dict[str, Any]:
    """A ``ha_call_service`` view with the effective domains, services and IDs.

    Raw ``operations``, ``target`` and ``data`` stay as sent so path rules on
    their structure still work. The top-level ``domain``, ``service`` and
    ``entity_id`` also expose what every row, target block and data target
    field names, so a rule written against the single-call vocabulary judges
    the whole call.
    """
    view = dict(args)
    domains: list[str] = []
    services: list[str] = []
    entity_ids: list[str] = []
    if isinstance(args.get("domain"), str):
        domains.append(args["domain"])
    if isinstance(args.get("service"), str):
        services.append(args["service"])
    entity_ids.extend(_entity_values(args.get("entity_id")))
    _collect_target_ids(entity_ids, args.get("target"))
    data = args.get("data")
    if isinstance(data, dict):
        entity_ids.extend(_entity_values(data.get("entity_id")))
    operations = args.get("operations")
    if isinstance(operations, list):
        for row in operations:
            _collect_row_args(domains, services, entity_ids, row)
    if domains:
        view["domain"] = _one_or_many(domains)
    if services:
        view["service"] = _one_or_many(services)
    if entity_ids:
        view["entity_id"] = _one_or_many(entity_ids)
    return view


def _effective_tool_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool_name == "ha_call_service":
        return _effective_call_service_args(args)
    return args


def has_unresolved_scene_members(name: str, args: dict[str, Any]) -> bool:
    """Whether a scene write adds device entities the gate cannot see.

    ``capture_devices`` members are read from the device registry inside the
    tool, after this module has judged the call, and can change between calls.
    """
    return name == "ha_config_set_scene" and bool(args.get("capture_devices"))


def _with_captured_entities(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with each ``capture_entities`` id also a key of ``config.entities``.

    The tool adds the captured states there, keyed by Core's lowercase
    entity_id, so a rule on those keys judges them like ones the caller wrote.
    Shapes the tool or Core refuses are returned unchanged.
    """
    captured = args.get("capture_entities")
    config = args.get("config")
    if tool_name != "ha_config_set_scene" or not isinstance(captured, list):
        return args
    if not isinstance(config, dict):
        return args
    entities = config.get("entities", {})
    if not isinstance(entities, dict):
        return args
    added: dict[str, Any] = {e.lower(): {} for e in captured if isinstance(e, str)}
    # A captured state replaces the caller's value for that entity.
    return {**args, "config": {**config, "entities": {**entities, **added}}}


KEYS_SEGMENT = "*~"
"""Path segment that fans out over a dict's keys (see ``iter_path_values``)."""

MISSING = object()
"""What ``iter_path_values(..., report_missing=True)`` yields for a dead end."""


def _arg_segments(path: str) -> list[str]:
    """``path``'s segments below ``args``; the leading ``args`` is optional."""
    parts = path.split(".")
    return parts[1:] if parts[0] == "args" else parts


def iter_path_values(
    args: dict[str, Any], path: str, *, report_missing: bool = False
) -> Iterator[Any]:
    """Yield every value the dotted path resolves to.

    The leading ``args`` segment is implicit and stripped. A ``*`` segment
    fans out across the current node — across dict values for dicts,
    across items for lists — so ``args.*`` yields every top-level
    argument, ``args.config.*`` yields each immediate value of ``config``,
    and so on. A ``*~`` segment (JSONPath-Plus syntax) fans out across a
    dict's KEYS instead, for arguments keyed by what they act on:
    ``args.config.entities.*~`` yields every entity ID in a scene, where
    ``*`` would yield only their target states. ``*~`` yields strings, so it
    is only valid as the last segment (``Predicate`` rejects it elsewhere).
    Empty iterator = no match.

    A branch that cannot continue (a missing key, a named segment on a value
    that is not a dict, a ``*`` on a scalar, or a ``*~`` on a list or a
    scalar) is skipped, unless ``report_missing``, which yields ``MISSING``
    for it instead and also for a ``*`` or ``*~`` over an empty container.
    Allow mode needs that: an operation without the constrained field is a
    value the predicate never saw.
    """
    parts = _arg_segments(path)

    def walk(cur: Any, rest: list[str]) -> Iterator[Any]:
        if not rest:
            yield cur
            return
        head, tail = rest[0], rest[1:]
        if head in ("*", KEYS_SEGMENT):
            children = _children(cur, keys=head == KEYS_SEGMENT)
            if report_missing and not children:
                # An empty container is a dead end too: the branch holds no
                # value the predicate could examine.
                children = None
        elif isinstance(cur, dict) and head in cur:
            children = [cur[head]]
        else:
            children = None
        if children is None:
            if report_missing:
                yield MISSING
            return
        for child in children:
            yield from walk(child, tail)

    yield from walk(args, parts)


def _children(node: Any, *, keys: bool = False) -> Iterable[Any] | None:
    """What a ``*`` (or, with ``keys``, ``*~``) segment fans out over.

    None for a scalar, and for a list under ``keys``: a list has no keys.
    """
    if isinstance(node, dict):
        return list(node) if keys else node.values()
    if isinstance(node, (list, tuple)) and not keys:
        return node
    return None


def _ci(x: Any, strict: bool = False) -> Any:
    """Lower-case strings for case-insensitive comparison; pass other
    types through unchanged so type semantics (int != "1") survive.
    Used on both sides of the equality and membership ops — security gates
    should fire whether the caller wrote 'Lock' or 'LOCK' or 'lock'.

    ``strict`` keeps the case; ``match_predicate`` explains why allow mode
    compares both ways."""
    return x.lower() if isinstance(x, str) and not strict else x


def _contains_matches(val: Any, pv: Any, strict: bool) -> bool:
    if isinstance(val, str) and isinstance(pv, str):
        return _ci(pv, strict) in _ci(val, strict)
    # Outside strict mode, mirror the case-insensitive treatment that ``eq``
    # / ``in`` / ``not_in`` apply: a rule listing ``["light.kitchen"]``
    # must match an LLM passing ``"Light.Kitchen"``. Per-element
    # ``_ci`` guards non-string entries so mixed-type collections
    # (e.g. ``[1, "two"]``) keep their natural equality semantics.
    return isinstance(val, (list, tuple, set)) and any(
        _ci(pv, strict) == _ci(x, strict) for x in val
    )


def _numeric_matches(val: Any, op: str, pv: Any) -> bool:
    try:
        return bool(val > pv) if op == "gt" else bool(val < pv)
    except TypeError:
        # Numeric rule against a non-numeric arg value — log so
        # users can tell their "temperature > 30" rule isn't
        # silently never firing because the arg is a string.
        logger.debug(
            "policy: %s type-mismatch (val=%r pv=%r) — predicate skipped",
            op,
            val,
            pv,
        )
        return False


def _op_matches(val: Any, op: str, pv: Any, strict: bool = False) -> bool:
    """Apply one op to one concrete value. Predicate dispatches over
    the candidate values (which may be many for wildcard paths).

    String comparisons are case-insensitive (security gates shouldn't
    care whether the LLM lowercased its args) unless ``strict`` (see
    ``_ci``). Non-string types preserve their natural comparison semantics.
    """
    match op:
        case "eq":
            return bool(_ci(val, strict) == _ci(pv, strict))
        case "neq":
            return bool(_ci(val, strict) != _ci(pv, strict))
        case "in":
            return _ci(val, strict) in [_ci(x, strict) for x in (pv or [])]
        case "not_in":
            return _ci(val, strict) not in [_ci(x, strict) for x in (pv or [])]
        case "regex":
            # `regex` is re.search (substring match). Anchor with ^...$
            # for full-match. re.IGNORECASE (unless strict) so '^light\.'
            # matches 'Light.x'.
            return (
                isinstance(val, str)
                and isinstance(pv, str)
                and re.search(pv, val, 0 if strict else re.IGNORECASE) is not None
            )
        case "contains":
            return _contains_matches(val, pv, strict)
        case "gt" | "lt":
            return _numeric_matches(val, op, pv)
    return False


def match_predicate(
    predicate: Predicate, args: dict[str, Any], *, strict: bool = False
) -> bool:
    """Whether ``predicate`` holds for ``args``.

    Outside allow mode the predicate matches when ANY value at the path
    satisfies the op: each value at a wildcard, and for a list or a
    comma-separated or whitespace-padded string also each item Home
    Assistant reads out of it (``_with_parts``).

    ``strict`` is allow mode, where a match APPROVES the call, so every
    ambiguity must resolve towards "no match":

    - EVERY branch the path reaches must hold the field, ``exists``
      included, so ``args.operations.*.parameters.brightness`` does not
      approve a batch whose unlock operation carries no ``parameters`` (or
      an empty one), and ``args.*.entity_id`` does not approve a ``target``
      object that names only an area. A scalar argument lacks every field,
      so ``args.*.<field>`` approves no call that also has one. The
      remaining rules do not apply to ``exists``.
    - EVERY value must satisfy the op, and a list found at the path counts
      as its items, so an approval naming ``light.a`` covers neither an
      ``operations`` list nor an ``entity_id`` list that also names a lock.
    - A string with a comma or surrounding whitespace never matches: Home
      Assistant splits ``"light.a, lock.x"`` into two entity IDs and strips
      each, so the string would stand for values the op never saw.
    - A dict value (an object argument) can only be matched exactly, by
      ``eq`` or ``in``; ``neq "lock.x"`` says nothing about what the object
      holds, so it must not approve it.
    - The op must hold both case-sensitively and case-insensitively. A
      positive op (``eq``, ``in``) then needs the exact case, so
      ``home/bridge`` does not approve the different MQTT topic
      ``Home/Bridge``; a negated op (``neq``, ``not_in``) cannot be
      satisfied by a case variant, because Home Assistant lower-cases
      domains, services and entity IDs and would run ``LOCK`` as ``lock``.
    """
    values = list(iter_path_values(args, predicate.path, report_missing=strict))
    if not values or any(v is MISSING for v in values):
        return False
    if predicate.op == "exists":
        return True
    if not strict:
        return any(
            _op_matches(v, predicate.op, predicate.value) for v in _with_parts(values)
        )
    values = list(_flatten_lists(values))
    if not values:
        return False
    return all(
        not _splits_into_other_values(v)
        and (not isinstance(v, dict) or predicate.op in ("eq", "in"))
        and _op_matches(v, predicate.op, predicate.value, strict=True)
        and _op_matches(v, predicate.op, predicate.value)
        for v in values
    )


def _with_parts(values: Iterable[Any]) -> Iterator[Any]:
    """Each value, then the values Home Assistant reads out of it.

    A list stands for its items, and a string with a comma or surrounding
    whitespace for its comma-split, stripped parts, so ``eq "sun.sun"`` must
    also gate ``["sun.sun"]`` and ``"sun.sun, zone.home"``. The value itself
    is still tried as well, so a match it gave before is never lost: a
    negated op (``neq``, ``not_in``) that held for the whole list still
    holds. Free text is split too and can gate a call it did not before;
    without the argument's type that is the safe direction.
    """
    for value in values:
        yield value
        if isinstance(value, (list, tuple)):
            yield from _with_parts(value)
        elif _splits_into_other_values(value):
            yield from (part.strip() for part in value.split(",") if part.strip())


def _splits_into_other_values(value: Any) -> bool:
    return isinstance(value, str) and ("," in value or value != value.strip())


def _flatten_lists(values: Iterable[Any]) -> Iterator[Any]:
    for value in values:
        if isinstance(value, (list, tuple)):
            yield from _flatten_lists(value)
        else:
            yield value


def match_rule(
    rule: Rule, tool_name: str, args: dict[str, Any], *, strict: bool = False
) -> bool:
    if rule.tool_name not in ("*", tool_name):
        return False
    args = _effective_tool_args(tool_name, args)
    captured = _with_captured_entities(tool_name, args)
    if captured is args:
        return all(match_predicate(p, args, strict=strict) for p in rule.when)
    if strict:
        # Under an allow list a condition must hold for the entities the scene
        # will store; only the whole argument object lists capture_entities itself.
        return all(
            match_predicate(p, args if p.path == "args" else captured, strict=True)
            for p in rule.when
        )
    # In a require-approval list the captured ids may only add matches.
    return all(
        match_predicate(p, args) or match_predicate(p, captured) for p in rule.when
    )


class RetiredArgumentRule(Rule):
    """A rule that gates a call only because it reads ``retired_argument``,
    which its tool no longer takes (``_retired_argument``)."""

    retired_argument: str


class RetiredToolRule(Rule):
    """A rule for a retired tool that keeps gating its replacement.

    ``ha_bulk_control`` rules are not re-keyed to ``ha_call_service`` because
    the folded tool has a wider surface (single calls, ws_command). Such a
    rule holds every call of the replacement tool until the operator rewrites
    or removes it.
    """

    retired_tool: str
    replacement_tool: str


def matched_rule_payload(
    rule: Rule, *, mode: Literal["python", "json"] = "python"
) -> dict[str, Any]:
    """The ``matched_rule`` an approval names, with the reason a stale rule
    gated the call; ``mode`` is each predicate's ``model_dump`` mode."""
    payload: dict[str, Any] = {
        "tool_name": rule.tool_name,
        "when": [p.model_dump(mode=mode) for p in rule.when],
    }
    if isinstance(rule, RetiredArgumentRule):
        payload["reason"] = (
            f"{rule.tool_name} no longer takes the argument "
            f"'{rule.retired_argument}' this rule reads, so the rule can never "
            "match and holds every call of the tool instead; rewrite or remove it"
        )
    elif isinstance(rule, RetiredToolRule):
        payload["reason"] = (
            f"The rule is for the retired tool '{rule.retired_tool}' and was not "
            f"applied to '{rule.replacement_tool}', which has a wider surface, so "
            "it holds every call of the tool instead; rewrite or remove it"
        )
    return payload


def find_matching_rule(
    tool_name: str,
    args: dict[str, Any],
    policy: Policy,
    declared: Collection[str] | None = None,
) -> Rule | None:
    """First rule gating this call under a require-approval list, else None.

    ``declared`` are the tool's parameter names; with them a rule on an
    argument the tool no longer takes gates every call no rule matches
    (``_retired_argument``), as a ``RetiredArgumentRule`` with no remember
    window: that window was set for the calls it used to match, not for every
    call.
    """
    if policy.rule_effect != "require_approval":
        return None
    for rule in policy.rules:
        if match_rule(rule, tool_name, args):
            return rule
    if tool_name == "ha_call_service":
        for rule in policy.rules:
            if (
                rule.tool_name in POLICY_RULES_NOT_REKEYED
                and RENAMED_TOOLS.get(rule.tool_name) == tool_name
            ):
                return RetiredToolRule(
                    tool_name=rule.tool_name,
                    when=rule.when,
                    retired_tool=rule.tool_name,
                    replacement_tool=tool_name,
                )
    if declared is not None:
        for rule in policy.rules:
            if argument := _retired_argument(rule, tool_name, declared):
                return RetiredArgumentRule(
                    tool_name=rule.tool_name,
                    when=rule.when,
                    retired_argument=argument,
                )
    return None


def _retired_argument(
    rule: Rule, tool_name: str, declared: Collection[str]
) -> str | None:
    """The argument a rule written for ``tool_name`` reads, which it does not declare.

    Such a rule was written for a parameter the tool has since dropped or
    renamed, and can never match again. Under a require-approval list it gates
    every call instead (fail closed), and when no other rule matches the
    approval names it, so the operator learns the rule needs rewriting. A ``*``
    rule and a path starting at a wildcard or at ``args`` itself name no
    argument of one tool.
    """
    if rule.tool_name != tool_name:
        return None
    for predicate in rule.when:
        parts = _arg_segments(predicate.path)
        if parts and parts[0] not in ("*", KEYS_SEGMENT, *declared):
            return parts[0]
    return None


TARGET_ARGUMENTS = ("entity_id", "target", "operations", "data")
"""Arguments that name the entities a call reaches, directly or after expansion."""


def _data_path_reaches_target(rest: list[str]) -> bool:
    """Whether a path below ``args.data`` can inspect a target member."""
    if not rest:
        return True
    head = rest[0]
    return head in (*TARGET_SELECTION_KEYS, "*", KEYS_SEGMENT)


def _operations_path_reaches_target(rest: list[str]) -> bool:
    """Whether a path below ``args.operations`` can inspect a row's target."""
    if not rest:
        return True
    if rest[0] not in ("*", KEYS_SEGMENT):
        return False
    after_row = rest[1:]
    if not after_row:
        return True
    field = after_row[0]
    if field in ("domain", "service"):
        return False
    if field in ("entity_id", "target", "*", KEYS_SEGMENT):
        return True
    if field == "data":
        return _data_path_reaches_target(after_row[1:])
    return False


def _predicate_reaches_target(path: str) -> bool:
    """Whether ``path`` can inspect entities a dynamic call resolves to later.

    A leading wildcard always reaches targets: it fans out over every value
    at that level, including ``target``, ``data`` and ``operations``. A
    literal path reaches one when it starts at ``entity_id``, ``target``, a
    target member inside ``data``, or an operation row's entity/target/data.
    ``args.domain``, ``args.service`` and an operation row's fixed
    ``domain``/``service`` do not reach a target and already got a precise
    match attempt.
    """
    parts = _arg_segments(path)
    if not parts:
        return False
    head = parts[0]
    if head in ("*", KEYS_SEGMENT):
        return True
    if head in ("entity_id", "target"):
        return True
    if head == "data":
        return _data_path_reaches_target(parts[1:])
    if head == "operations":
        return _operations_path_reaches_target(parts[1:])
    return False


def _rule_reads_scene_capture(rule: Rule, tool_name: str, args: dict[str, Any]) -> bool:
    """Whether ``rule`` can reach what a scene capture writes after the gate:
    the states it stores in ``args.config.entities``, the ``metadata`` it
    marks, and the keys of ``config``, which gains both. With
    ``capture_entities`` alone the entity keys are the call's own, which
    ``_with_captured_entities`` adds, so a path ending at them is judged as
    usual. Each of the path's first two segments is the literal or ``*``; a
    path that stops above the field reaches it too, except bare ``args``,
    which compares the whole call."""
    devices = has_unresolved_scene_members(tool_name, args)
    entities = tool_name == "ha_config_set_scene" and args.get("capture_entities")
    if not (devices or entities):
        return False
    for p in rule.when:
        parts = _arg_segments(p.path)
        if not devices and parts[1:] == ["entities", KEYS_SEGMENT]:
            continue
        if parts[1:] == [KEYS_SEGMENT] and parts[0] in ("config", "*"):
            return True
        for field in ("entities", "metadata"):
            pairs = zip(parts, ("config", field), strict=False)
            if parts and all(seg in (want, "*") for seg, want in pairs):
                return True
    return False


def _rule_reaches_targets(rule: Rule) -> bool:
    """Whether ``rule`` inspects entities that a dynamic call may still change.

    A scope ``ha_call_service`` target carries ``args.target.area_id`` and its
    siblings: the entities that will actually be reached are resolved inside
    the tool, after this middleware runs. A rule predicate that can reach a
    target-naming argument (exact, prefixed, or via a leading wildcard -- see
    ``_predicate_reaches_target``) can therefore never get a fair match
    attempt against such a call and needs the fail-safe below. A rule whose
    predicates only ever address fields fixed at gate time (e.g.
    ``args.domain``) already got a fair, precise
    match attempt in ``find_matching_rule`` and must not be broadened into an
    unconditional gate.
    """
    return any(_predicate_reaches_target(p.path) for p in rule.when)


def evaluate(
    tool_name: str,
    args: dict[str, Any],
    policy: Policy,
    declared: Collection[str] | None = None,
) -> Verdict:
    """Decide whether one tool call requires approval under ``policy``.

    ``declared``: the tool's parameter names, see ``find_matching_rule``.
    """
    if policy.rule_effect == "require_approval":
        return _evaluate_require_approval_list(tool_name, args, policy, declared)
    return _evaluate_allow_list(tool_name, args, policy)


def _evaluate_allow_list(
    tool_name: str, args: dict[str, Any], policy: Policy
) -> Verdict:
    """Allow mode: a call runs only when some rule approves it.

    Unmatched calls, a ``ws_command`` call included, already require
    approval here (a bare ``ha_call_service`` or ``*`` rule does approve
    one), so the require-approval list's first fail-safe has
    no counterpart. The other two do: a rule that inspects target-naming
    arguments (``args.entity_id``, ``args.target``, ``args.operations``)
    cannot see the entities a dynamic call resolves to later, and one that can
    reach what a scene capture writes after the gate
    (``_rule_reads_scene_capture``) cannot see it, so neither may approve
    that call.
    """
    dynamic = has_dynamic_service_targets(tool_name, args)
    for rule in policy.rules:
        if not match_rule(rule, tool_name, args, strict=True):
            continue
        if dynamic and _rule_reaches_targets(rule):
            continue
        if _rule_reads_scene_capture(rule, tool_name, args):
            continue
        return Verdict.ALLOW
    return Verdict.REQUIRE_APPROVAL


def _evaluate_require_approval_list(
    tool_name: str,
    args: dict[str, Any],
    policy: Policy,
    declared: Collection[str] | None = None,
) -> Verdict:
    """Require-approval mode (the default): gate matching calls.

    A normal rule match (``find_matching_rule``) decides most calls. Three
    fail-safes broaden approval beyond an exact predicate match, each only
    when the operator has SOME rule that could plausibly apply: an
    unmatched ``ha_call_service`` ``ws_command`` call (no ``domain``/
    ``service`` args for a domain/service-keyed rule to match), a dynamic
    call whose entities resolve inside the tool -- a ``target`` naming an
    area, floor, device or label -- when a matching rule inspects those
    entities, and an
    ``ha_config_set_scene`` call with ``capture_entities`` or
    ``capture_devices`` when a rule for that tool or ``*`` can reach what the
    capture writes after the gate (``_rule_reads_scene_capture``). See the
    fail-safe blocks below for the full reasoning behind each.
    """
    if find_matching_rule(tool_name, args, policy, declared) is not None:
        return Verdict.REQUIRE_APPROVAL
    # ha_call_service exposes a raw WebSocket escape hatch (``ws_command``) that
    # carries no ``domain``/``service`` argument, so a rule keyed on
    # ``args.domain``/``args.service`` cannot match it and it would otherwise slip
    # through the fail-open default. If the operator has ANY rule that applies to
    # ha_call_service -- one scoped to it by name, or a wildcard ``*`` rule, which
    # ``match_rule`` treats as applying to every tool -- treat an unmatched
    # ws_command call as require-approval (fail safe) so the escape hatch cannot
    # sneak past that oversight. Blocking the call (require-approval) rather than
    # silently allowing it is the safe error direction for a raw WS escape hatch,
    # especially since the write-command blocklist is a deliberately
    # non-exhaustive wrapper-bypass list that leans on this gate.
    # Operators who want finer control can add a rule keyed on ``args.ws_command``.
    if (
        tool_name == "ha_call_service"
        and args.get("ws_command")
        and any(rule.tool_name in ("ha_call_service", "*") for rule in policy.rules)
    ):
        return Verdict.REQUIRE_APPROVAL
    # Entities that resolve inside the tool are invisible to this gate: a
    # ``target`` naming an area, floor, device or label. A rule that inspects a
    # target-naming argument (args.entity_id, args.target, args.operations)
    # cannot see what such a call will reach. Fail safe only for rules that
    # depend on that unresolved data — a rule fully expressed over fields fixed
    # at gate time (e.g. args.domain) already had its precise shot at matching
    # above, and broadening it here would defeat a deliberately conditional rule
    # (a rule scoped to domain == "lock" must not gate a "light" call).
    if has_dynamic_service_targets(tool_name, args) and any(
        rule.tool_name in (tool_name, "*") and _rule_reaches_targets(rule)
        for rule in policy.rules
    ):
        return Verdict.REQUIRE_APPROVAL
    # The same for what a scene capture writes inside the tool.
    if any(
        rule.tool_name in ("ha_config_set_scene", "*")
        and _rule_reads_scene_capture(rule, tool_name, args)
        for rule in policy.rules
    ):
        return Verdict.REQUIRE_APPROVAL
    return Verdict.ALLOW
