"""Find handwritten copies of Home Assistant's own rules in the server and component.

#2632 moves every tool onto what Home Assistant serves: Core's registries,
schemas, flows and errors, through the component, with Core's API as the
fallback. A copy kept by hand drifts the day Core changes. This module finds
five kinds of copy; ``scripts/native_contract_ratchet.py`` decides which of
them fail.

- ``core-value``: a value from one of Core's vocabularies, read from the
  installed Core (flow result types, config entry states and sources, registry
  disablers and hiders, entity categories, selector names, integration
  domains), compared with the key it is kept under (``entry.state ==
  "loaded"``, ``"hassio" in components``); a Core key tested against None
  (``disabled_by is None``); or a set, list or tuple, a ``Literal`` included,
  made up only of values from one Core vocabulary, where the fields of a
  registry entry, a storage collection and an automation or script config
  count too. A ``Literal`` of a single Core value counts as well.
- ``string-list``: a module or class constant holding a collection of strings,
  in the tool, client and component code.
- ``refusal``: an error the server raises itself for input it judges invalid
  (``create_validation_error``, an ``ErrorCode`` among ``REFUSAL_CODES``, or
  ``vol.Invalid`` / ``ServiceValidationError`` with a text of its own), before
  or instead of Core's answer.
- ``judged-read``: an ``if`` that compares the input with something the
  function read (a value from an ``await``; an awaited plain function counts only
  when an argument's name contains ``client`` or ends in ``hass``) and then
  refuses it, itself or through a function of the same file: the verdict is the
  server's even though the list is Core's. It is keyed by the ``if`` test, or by
  the comparison that a name in the test holds, apart from the refusal. A
  refusal after an ``if`` that returned is not matched.
- ``result-prose``: text written into a result under ``error``, ``warning(s)``,
  ``hint(s)``, ``message`` or ``note(s)``, or as the message of an error the
  server builds or raises (``ToolError``, or ``HomeAssistantError`` and
  ``send_error`` in the component); text joined with ``+`` or ``%``, built with
  ``.format`` or picked by a condition counts too.
- ``frontend-internals``: component code that depends on how the frontend is
  written inside: a call that reads its minified source or runs an expression
  cut from it (``FRONTEND_SOURCE_READS``), or JavaScript of ours that uses a
  private ``._member``. Either breaks with the next frontend release. It is
  keyed by the call, or by the private member.

Code inside a function marked ``no_component_only`` is scanned too, and its
findings are marked ``frozen``: the routes for installations without the
component are frozen (docs/agents/native-core-contracts.md), so they keep what
they have, but they get nothing new. A module constant that only such
functions read, and no file imports or reads through its module, is part of
their route and marked the same way.

Each finding is keyed by its file, the definition around it and its source
expression as ``ast.unparse`` writes it, so formatting does not change the
key but any edit to the expression does.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import pkgutil
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal, NamedTuple

from stand_in_syntax import literal_text  # type: ignore[import-not-found]

_string: Callable[[ast.AST], str | None] = literal_text

type Rule = Literal[
    "core-value",
    "string-list",
    "refusal",
    "judged-read",
    "result-prose",
    "frontend-internals",
]
CORE_VALUE: Rule = "core-value"
STRING_LIST: Rule = "string-list"
REFUSAL: Rule = "refusal"
JUDGED_READ: Rule = "judged-read"
RESULT_PROSE: Rule = "result-prose"
FRONTEND_INTERNALS: Rule = "frontend-internals"
RULES: tuple[Rule, ...] = (
    CORE_VALUE,
    STRING_LIST,
    REFUSAL,
    JUDGED_READ,
    RESULT_PROSE,
    FRONTEND_INTERNALS,
)

# core-value is scanned across both production trees; the other rules cover
# the code that builds tool results: the tools, the clients and the component.
CORE_VALUE_TREES = ("src/ha_mcp/", "custom_components/ha_mcp_tools/")
RESULT_TREES = (
    "src/ha_mcp/tools/",
    "src/ha_mcp/client/",
    "custom_components/ha_mcp_tools/",
)

COMPONENT_TREE = "custom_components/ha_mcp_tools/"
# The FrontendBuild methods #2632 removed, which handed out the minified source
# or ran a piece of it: a call by one of these names brings one back.
FRONTEND_SOURCE_READS = frozenset(
    {"module_body", "export_definitions", "export_where", "run_expression"}
)
_JAVASCRIPT = re.compile(r"\bfunction\b|=>|\bdocument\.|\bthis\\?\.")
# A page's methods that run their text argument as JavaScript, marked or not.
JAVASCRIPT_RUNNERS = frozenset({"load", "call", "_run"})
_PRIVATE_MEMBER = re.compile(r"[\w$)\]]\s*(?:\\|\?)?\.\s*(_[A-Za-z][\w$]*)")


def _text_of(node: ast.expr) -> str | None:
    """A string constant's text, or an f-string's with ``x`` for each value."""
    if isinstance(node, ast.JoinedStr):
        parts = [v.value if isinstance(v, ast.Constant) else "x" for v in node.values]
        return "".join(map(str, parts))
    return _string(node)


PROSE_KEYS = frozenset(
    {"error", "warning", "warnings", "hint", "hints", "message", "note", "notes"}
)
# Error codes that say the input was judged invalid, as opposed to an answer
# that failed, timed out or was not found.
REFUSAL_CODES = frozenset(
    {
        "VALIDATION_FAILED",
        "VALIDATION_INVALID_JSON",
        "VALIDATION_INVALID_PARAMETER",
        "VALIDATION_MISSING_PARAMETER",
        "ENTITY_INVALID_ID",
        "ENTITY_DOMAIN_MISMATCH",
        "SERVICE_INVALID_DOMAIN",
        "SERVICE_INVALID_ACTION",
        "CONFIG_INVALID",
        "CONFIG_MISSING_REQUIRED_FIELDS",
        "CONFIG_VALIDATION_FAILED",
    }
)
# Answering "not found" for a name missing from a list is a verdict too.
VERDICT_CODES = REFUSAL_CODES | {"ENTITY_NOT_FOUND", "RESOURCE_NOT_FOUND"}
# The errors our code raises with a text of its own, and the argument holding it.
ERROR_BUILDERS = {
    "create_error_response": 1,
    "create_validation_error": 0,
    "ToolError": 0,
    "HomeAssistantError": 0,
    "send_error": 2,
}
NO_COMPONENT_DECORATOR = "no_component_only"
# What the component raises for input it judges invalid.
INVALID_ERRORS = frozenset({"Invalid", "ServiceValidationError"})
# Lists Python itself reads, never data.
PYTHON_NAMES = frozenset({"__all__", "__slots__"})

# The keys each enum vocabulary is read under. A literal from the vocabulary
# compared with a read of one of these keys is a decision Core owns.
ENUM_KEYS: dict[str, frozenset[str]] = {
    "FlowResultType": frozenset({"type"}),
    "ConfigEntryState": frozenset({"state"}),
    "ConfigEntrySource": frozenset({"source"}),
    "RegistryEntryDisabler": frozenset({"disabled_by"}),
    "DeviceEntryDisabler": frozenset({"disabled_by"}),
    "ConfigEntryDisabler": frozenset({"disabled_by"}),
    "RegistryEntryHider": frozenset({"hidden_by"}),
    "EntityCategory": frozenset({"entity_category"}),
    "Selector": frozenset({"type", "selector"}),
    # Which integration is loaded (hass.config.components) or provides an
    # entity (its platform). An entity's own domain is left out: tools route
    # on it to pick Core's API for that domain.
    "integration domain": frozenset({"components", "platform"}),
}
# Keys whose None means something Core decides (enabled, visible, primary).
NONE_KEYS = frozenset({"disabled_by", "hidden_by", "entity_category"})
# Each storage collection and the schemas Core validates its items with.
STORAGE_COLLECTIONS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(
        (
            "counter",
            "input_boolean",
            "input_button",
            "input_datetime",
            "input_number",
            "input_select",
            "input_text",
            "timer",
        ),
        ("STORAGE_FIELDS",),
    ),
    "person": ("CREATE_FIELDS", "UPDATE_FIELDS"),
    "schedule": ("BASE_SCHEMA", "STORAGE_SCHEDULE_SCHEMA"),
    "tag": ("CREATE_FIELDS", "UPDATE_FIELDS"),
    "zone": ("CREATE_FIELDS", "UPDATE_FIELDS"),
}
SEQUENCES = (ast.Set, ast.List, ast.Tuple)


class Key(NamedTuple):
    """What identifies a finding: any change to one of these is a new one."""

    path: str
    rule: Rule
    symbol: str
    expr: str


class Vocabularies(NamedTuple):
    """Core's vocabularies: the enums also count in comparisons, the fields
    only as a whole collection."""

    enums: dict[str, frozenset[str]]
    fields: dict[str, frozenset[str]]


@dataclass(frozen=True)
class Finding:
    """One handwritten copy: where it is and the expression that holds it."""

    path: str
    rule: Rule
    symbol: str
    expr: str
    line: int = dataclasses.field(compare=False)
    detail: str = dataclasses.field(default="", compare=False)
    # Inside a function that serves only installations without the component.
    frozen: bool = dataclasses.field(default=False, compare=False)

    @property
    def key(self) -> Key:
        return Key(self.path, self.rule, self.symbol, self.expr)


def _enum_values(enum: type[Enum]) -> frozenset[str]:
    return frozenset(m.value for m in enum if isinstance(m.value, str))


def _schema_keys(schema: Any) -> frozenset[str]:
    """The mapping keys a Core schema declares, through its combinators."""
    keys: set[str] = set()
    mapping = getattr(schema, "schema", schema)
    if isinstance(mapping, dict):
        keys.update(str(key) for key in mapping)
    for validator in getattr(schema, "validators", ()) or ():
        keys |= _schema_keys(validator)
    return frozenset(keys)


def _entry_fields(entry_type: type) -> frozenset[str]:
    attrs = importlib.import_module("attrs")
    if attrs.has(entry_type):
        return frozenset(field.name for field in attrs.fields(entry_type))
    return frozenset(field.name for field in dataclasses.fields(entry_type))


def _integration_domains() -> frozenset[str]:
    """The integrations the installed Core ships."""
    components = importlib.import_module("homeassistant.components")
    return frozenset(
        module.name
        for module in pkgutil.iter_modules(components.__path__)
        if module.ispkg
    )


def core_vocabularies() -> Vocabularies:
    """Read Core's vocabularies from the installed Core."""
    config_entries = importlib.import_module("homeassistant.config_entries")
    const = importlib.import_module("homeassistant.const")
    flow = importlib.import_module("homeassistant.data_entry_flow")
    selector = importlib.import_module("homeassistant.helpers.selector")
    registries = {
        name: importlib.import_module(f"homeassistant.helpers.{name}")
        for name in (
            "entity_registry",
            "device_registry",
            "area_registry",
            "floor_registry",
            "label_registry",
        )
    }
    enums = {
        "FlowResultType": _enum_values(flow.FlowResultType),
        "ConfigEntryState": _enum_values(config_entries.ConfigEntryState),
        "ConfigEntrySource": frozenset(
            value
            for name, value in vars(config_entries).items()
            if name.startswith("SOURCE_") and isinstance(value, str)
        ),
        "RegistryEntryDisabler": _enum_values(
            registries["entity_registry"].RegistryEntryDisabler
        ),
        "RegistryEntryHider": _enum_values(
            registries["entity_registry"].RegistryEntryHider
        ),
        "DeviceEntryDisabler": _enum_values(
            registries["device_registry"].DeviceEntryDisabler
        ),
        "ConfigEntryDisabler": _enum_values(config_entries.ConfigEntryDisabler),
        "EntityCategory": _enum_values(const.EntityCategory),
        "Selector": frozenset(str(name) for name in selector.SELECTORS),
        "integration domain": _integration_domains(),
    }
    if set(enums) != set(ENUM_KEYS):
        raise RuntimeError(
            f"ENUM_KEYS does not match the enums: {set(enums) ^ set(ENUM_KEYS)}"
        )
    fields = {
        "RegistryEntry": _entry_fields(registries["entity_registry"].RegistryEntry),
        "DeviceEntry": _entry_fields(registries["device_registry"].DeviceEntry),
        "AreaEntry": _entry_fields(registries["area_registry"].AreaEntry),
        "FloorEntry": _entry_fields(registries["floor_registry"].FloorEntry),
        "LabelEntry": _entry_fields(registries["label_registry"].LabelEntry),
        "automation config": _schema_keys(
            importlib.import_module(
                "homeassistant.components.automation.config"
            ).PLATFORM_SCHEMA
        ),
        "script config": _schema_keys(
            importlib.import_module(
                "homeassistant.components.script.config"
            ).SCRIPT_ENTITY_SCHEMA
        ),
    }
    for domain, schema_names in STORAGE_COLLECTIONS.items():
        module = importlib.import_module(f"homeassistant.components.{domain}")
        found: set[str] = set()
        for name in schema_names:
            found |= _schema_keys(getattr(module, name, None))
        fields[f"{domain} storage collection"] = frozenset(found)
    for name, values in {**enums, **fields}.items():
        if not values:
            raise RuntimeError(f"Core gave no values for the {name} vocabulary")
    return Vocabularies(enums, fields)


def _is_text(node: ast.AST) -> bool:
    """A text literal with a letter in it, also when joined (``+``, ``%``),
    ``.format``-ted or picked by a condition (``a if b else c``, ``a or b``)."""
    if (text := _string(node)) is not None:
        return any(map(str.isalpha, text))
    if isinstance(node, ast.JoinedStr):
        return any(_is_text(part) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        return _is_text(node.value)
    if isinstance(node, ast.IfExp):
        return _is_text(node.body) or _is_text(node.orelse)
    if isinstance(node, ast.BoolOp):
        return any(_is_text(value) for value in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _is_text(node.left) or _is_text(node.right)
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
        and _is_text(node.func.value)
    )


def _key_read(node: ast.AST) -> str | None:
    """The key an expression reads: ``x.key``, ``x["key"]``, ``x.get("key")``,
    ``x.setdefault("key", ...)`` or a variable of that name."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript):
        return _string(node.slice)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"get", "setdefault"}
        and node.args
    ):
        return _string(node.args[0])
    return None


def _string_collection(node: ast.AST) -> list[str] | None:
    """The strings of a non-empty literal set, list or tuple, or of one passed
    alone to ``frozenset``, ``set``, ``tuple`` or ``list``, when it holds
    string constants only."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "set", "tuple", "list"}
        and len(node.args) == 1
        and not node.keywords
    ):
        node = node.args[0]
    if not isinstance(node, SEQUENCES) or not node.elts:
        return None
    values = [_string(element) for element in node.elts]
    if any(value is None for value in values):
        return None
    return [value for value in values if value is not None]


def _decorator_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _error_code(node: ast.AST) -> str | None:
    """The name of ``ErrorCode.X`` (or ``errors.ErrorCode.X``)."""
    if isinstance(node, ast.Attribute) and _decorator_name(node.value) == "ErrorCode":
        return node.attr
    return None


def _refuses(node: ast.AST) -> bool:
    """Whether ``node`` holds an error that judges the input."""
    return any(
        _decorator_name(call.func) == "create_validation_error"
        or any(
            _error_code(argument) in VERDICT_CODES
            for argument in (*call.args, *(k.value for k in call.keywords))
        )
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
    )


def _own_name(function: ast.expr) -> str | None:
    """The name of a called function of this file: ``f(...)`` or ``self.f(...)``."""
    if isinstance(function, ast.Attribute):
        owner = function.value
        own = isinstance(owner, ast.Name) and owner.id in {"self", "cls"}
        return function.attr if own else None
    return function.id if isinstance(function, ast.Name) else None


def _only_refuses(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether a call of ``function`` is a refusal: it never returns."""
    branches = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.Return)
    never_returns = function.returns is not None and (
        _decorator_name(function.returns) == "NoReturn"
    )
    return _refuses(function) and (
        never_returns or not any(isinstance(s, branches) for s in function.body)
    )


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _inputs(node: ast.AST) -> set[str]:
    """The names in ``node`` that are no constant (``LIMIT``, ``module.LIMIT``)."""
    constants = {
        id(n.value)
        for n in ast.walk(node)
        if isinstance(n, ast.Attribute) and n.attr.isupper()
    }
    return {
        n.id
        for n in ast.walk(node)
        if isinstance(n, ast.Name) and id(n) not in constants and not n.id.isupper()
    }


def _assigned(function: ast.AST) -> list[tuple[set[str], ast.expr]]:
    """Every assignment in ``function``: the names it sets and the value."""
    return [
        (_names(target), node.value)
        for node in ast.walk(function)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
        and node.value is not None
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    ]


def _reads(node: ast.AST) -> bool:
    """Whether ``node`` awaits something Home Assistant may have answered: any
    call but one of a plain function that is handed neither a client nor
    ``hass``."""
    for awaited in (n.value for n in ast.walk(node) if isinstance(n, ast.Await)):
        if not (isinstance(awaited, ast.Call) and isinstance(awaited.func, ast.Name)):
            return True
        given = [*awaited.args, *(k.value for k in awaited.keywords)]
        if any(
            "client" in _decorator_name(a) or _decorator_name(a).endswith("hass")
            for a in given
        ):
            return True
    return False


def _read_names(function: ast.AST) -> set[str]:
    """The names in ``function`` that hold something read from Home Assistant or
    come from it."""
    values = _assigned(function)
    read: set[str] = set()
    while True:
        found = {
            name
            for targets, value in values
            if _names(value) & read or _reads(value)
            for name in targets
        }
        if found <= read:
            return read
        read |= found


def _against_read(node: ast.AST, read: set[str]) -> bool:
    """Whether ``node`` holds a comparison of something in ``read`` with an
    input: a name that is neither read nor a constant."""
    for test in ast.walk(node):
        if not isinstance(test, ast.Compare):
            continue
        # "x is None" beside another such test only counts the parameters given.
        operands = (test.left, *test.comparators)
        sides = [set() if isinstance(o, ast.Compare) else _inputs(o) for o in operands]
        # A side that reads counts as a whole: the names in its call are no inputs.
        awaits = [_reads(operand) for operand in operands]
        for index, operator in enumerate(test.ops):
            if isinstance(operator, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)) and any(
                (awaits[one] or sides[one] & read)
                and not awaits[other]
                and sides[other] - read
                for one, other in ((index, index + 1), (index + 1, index))
            ):
                return True
    return False


class _Scanner(ast.NodeVisitor):
    """Walk one file, tracking the definition each node sits in."""

    def __init__(self, path: str, vocabularies: Vocabularies) -> None:
        self.path = path
        self.enums = vocabularies.enums
        self.fields = vocabularies.fields
        self.stack: list[str] = []
        self.frozen = 0
        self.findings: list[Finding] = []
        self.core_values = path.startswith(CORE_VALUE_TREES)
        self.results = path.startswith(RESULT_TREES)
        # Collections a matching comparison already reported.
        self.seen: set[int] = set()
        self.docstrings: set[int] = set()
        # This file's functions whose call is a refusal.
        self.refusers: set[str] = set()
        # The texts each scope of this file (the module, a function) gives a
        # name, and the scopes around the code being read, innermost last.
        self.named_texts: dict[int, dict[str, set[str]]] = {}
        self.scopes: list[ast.AST] = []
        # Per enclosing function: the names holding something it read, and the
        # comparisons of an input with those, by the name each is kept under.
        self.read: list[tuple[set[str], dict[str, ast.expr]]] = []

    def _add(self, rule: Rule, node: ast.AST, detail: str = "") -> None:
        self.findings.append(
            Finding(
                path=self.path,
                rule=rule,
                symbol=".".join(self.stack) or "<module>",
                expr=ast.unparse(node),
                line=getattr(node, "lineno", 0),
                detail=detail,
                frozen=self.frozen > 0,
            )
        )

    def _visit_definition(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    ) -> None:
        frozen = _is_frozen_definition(node)
        self.stack.append(node.name)
        self.frozen += frozen
        if self.results and isinstance(node, ast.ClassDef):
            self._constants(node.body)
        read = set() if isinstance(node, ast.ClassDef) else _read_names(node)
        mismatches = {
            name: value
            for targets, value in (_assigned(node) if read else ())
            if _against_read(value, read)
            for name in targets
        }
        self.read.append((read, mismatches))
        # A class body's names are not those of its methods.
        scoped = not isinstance(node, ast.ClassDef)
        if scoped:
            self.scopes.append(node)
        self.generic_visit(node)
        if scoped:
            self.scopes.pop()
        self.read.pop()
        self.frozen -= frozen
        self.stack.pop()

    visit_FunctionDef = _visit_definition
    visit_AsyncFunctionDef = _visit_definition
    visit_ClassDef = _visit_definition

    def visit_Module(self, node: ast.Module) -> None:
        self.scopes = [node]
        self._name_texts(node, node)
        if self.results:
            self._constants(node.body)
            self.refusers = {
                child.name
                for child in ast.walk(node)
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _only_refuses(child)
            }
        self.generic_visit(node)

    def _name_texts(self, node: ast.AST, scope: ast.AST) -> None:
        """Record the texts each scope gives a name."""
        for child in ast.iter_child_nodes(node):
            targets: list[ast.expr] = []
            if isinstance(child, ast.Assign):
                targets, value = child.targets, child.value
            elif isinstance(child, ast.AnnAssign) and child.value:
                targets, value = [child.target], child.value
            text = _text_of(value) if targets else None
            for target in targets:
                if text is not None and isinstance(target, ast.Name):
                    named = self.named_texts.setdefault(id(scope), {})
                    named.setdefault(target.id, set()).add(text)
            inner = isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            )
            self._name_texts(child, child if inner else scope)

    def _texts_named(self, name: str) -> set[str]:
        """Every text the nearest scope that binds ``name`` gives it; none for
        a parameter, which is its caller's."""
        for scope in reversed(self.scopes):
            if texts := self.named_texts.get(id(scope), {}).get(name):
                return texts
            arguments = getattr(scope, "args", None)
            if isinstance(arguments, ast.arguments) and any(
                isinstance(a, ast.arg) and a.arg == name for a in ast.walk(arguments)
            ):
                return set()
        return set()

    def _constants(self, body: list[ast.stmt]) -> None:
        for statement in body:
            targets: list[ast.expr]
            value: ast.expr | None
            if isinstance(statement, ast.Assign):
                targets, value = statement.targets, statement.value
            elif isinstance(statement, ast.AnnAssign):
                targets, value = [statement.target], statement.value
            else:
                continue
            if any(_key_read(target) in PYTHON_NAMES for target in targets):
                continue
            if value is not None and _string_collection(value) is not None:
                self._add(STRING_LIST, statement)

    # core-value

    def _vocabularies_of(self, value: str) -> list[str]:
        return [name for name, values in self.enums.items() if value in values]

    def visit_Compare(self, node: ast.Compare) -> None:
        if self.core_values:
            self._compare(node)
        self.generic_visit(node)

    def _compare(self, node: ast.Compare) -> None:
        left = node.left
        matched: set[str] = set()
        compared: list[ast.AST] = []
        for operator, right in zip(node.ops, node.comparators, strict=True):
            if isinstance(operator, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
                for side, other in ((left, right), (right, left)):
                    key = _key_read(other)
                    literals = side.elts if isinstance(side, SEQUENCES) else [side]
                    for literal in literals:
                        value = _string(literal)
                        if value is None or key is None:
                            continue
                        matched.update(
                            f"{name} value compared with {key!r}"
                            for name in self._vocabularies_of(value)
                            if key in ENUM_KEYS[name]
                        )
                    if isinstance(side, SEQUENCES):
                        compared.append(side)
            elif (
                isinstance(operator, (ast.Is, ast.IsNot))
                and isinstance(right, ast.Constant)
                and right.value is None
                and _key_read(left) in NONE_KEYS
            ):
                matched.add(f"{_key_read(left)!r} tested against None")
            left = right
        if matched:
            self._add(CORE_VALUE, node, "; ".join(sorted(matched)))
            self.seen.update(id(side) for side in compared)

    def _pure_collection(self, node: ast.AST) -> None:
        if id(node) in self.seen:
            return
        values = _string_collection(node)
        if values is None or len(set(values)) < 2:
            return
        for name, vocabulary in {**self.enums, **self.fields}.items():
            if set(values) <= vocabulary:
                self._add(CORE_VALUE, node, f"every value is a {name} value")
                return

    def visit_Set(self, node: ast.Set) -> None:
        if self.core_values:
            self._pure_collection(node)
        self.generic_visit(node)

    visit_List = visit_Set  # type: ignore[assignment]
    visit_Tuple = visit_Set  # type: ignore[assignment]

    def visit_Subscript(self, node: ast.Subscript) -> None:
        """``Literal["loaded"]``: one Core value is a copy as much as two."""
        value = _string(node.slice)
        if self.core_values and _decorator_name(node.value) == "Literal" and value:
            for name, vocabulary in {**self.enums, **self.fields}.items():
                if value in vocabulary:
                    self._add(CORE_VALUE, node, f"a {name} value")
                    break
        self.generic_visit(node)

    # judged-read, refusal and result-prose

    def visit_If(self, node: ast.If) -> None:
        if self.results and self.read and (judged := self._judges_read(node)):
            self._add(JUDGED_READ, judged)
        self.generic_visit(node)

    def _judges_read(self, node: ast.If) -> ast.expr | None:
        """The comparison ``node`` refuses on, when it is with something read."""
        # An ``if`` inside the ``else`` refuses on its own test.
        otherwise = [s for s in node.orelse if not isinstance(s, ast.If)]
        if not any(map(self._refuses_here, (*node.body, *otherwise))):
            return None
        read, mismatches = self.read[-1]
        if _against_read(node.test, read):
            return node.test
        held = sorted(_names(node.test) & mismatches.keys())
        return mismatches[held[0]] if held else None

    def _refuses_here(self, statement: ast.stmt) -> bool:
        return _refuses(statement) or any(
            _own_name(call.func) in self.refusers
            for call in ast.walk(statement)
            if isinstance(call, ast.Call)
        )

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and id(node) not in self.docstrings:
            self._javascript(node, node.value)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        # Read as one text: a member may follow an inserted value.
        self._javascript(node, _text_of(node) or "")
        for value in node.values:
            if isinstance(value, ast.FormattedValue):
                self.generic_visit(value)  # its value and its format

    def _javascript(self, node: ast.expr, text: str) -> None:
        """The private members JavaScript of ours uses."""
        if self.path.startswith(COMPONENT_TREE) and _JAVASCRIPT.search(text):
            for name in sorted(set(_PRIVATE_MEMBER.findall(text))):
                self._add(FRONTEND_INTERNALS, ast.copy_location(ast.Name(name), node))

    def visit_Call(self, node: ast.Call) -> None:
        if (
            self.path.startswith(COMPONENT_TREE)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in FRONTEND_SOURCE_READS
        ):
            self._add(FRONTEND_INTERNALS, node)
        if (
            self.path.startswith(COMPONENT_TREE)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in JAVASCRIPT_RUNNERS
        ):
            for argument in [*node.args, *(k.value for k in node.keywords)]:
                texts = (
                    self._texts_named(argument.id)
                    if isinstance(argument, ast.Name)
                    else {_text_of(argument) or ""}
                )
                # A text with a mark of JavaScript is found as any other is.
                names = [
                    name
                    for text in texts
                    if not _JAVASCRIPT.search(text)
                    for name in _PRIVATE_MEMBER.findall(text)
                ]
                for name in sorted(set(names)):
                    self._add(
                        FRONTEND_INTERNALS, ast.copy_location(ast.Name(name), argument)
                    )
        if self.results:
            self._error_built(node)
            self._prose_call(node)
        if (
            self.core_values
            and isinstance(node.func, ast.Name)
            and node.func.id in {"frozenset", "set", "tuple", "list"}
        ):
            self._pure_collection(node)
            if node.args:
                self.seen.add(id(node.args[0]))
        self.generic_visit(node)

    def _error_built(self, node: ast.Call) -> None:
        """A refusal, or an error built with a message of its own."""
        builder = _decorator_name(node.func)
        arguments = [*node.args, *(k.value for k in node.keywords)]
        if (
            builder == "create_validation_error"
            or any(_error_code(argument) in REFUSAL_CODES for argument in arguments)
            or (builder in INVALID_ERRORS and any(map(_is_text, arguments)))
        ):
            self._add(REFUSAL, node)
            return
        if builder not in ERROR_BUILDERS:
            return
        at = ERROR_BUILDERS[builder]
        message = next(
            (k.value for k in node.keywords if k.arg == "message"),
            node.args[at] if len(node.args) > at else None,
        )
        if message is not None and _is_text(message):
            self._add(RESULT_PROSE, node)

    def _prose_call(self, node: ast.Call) -> None:
        func = node.func
        name = _decorator_name(func)
        if (
            (
                isinstance(func, ast.Attribute)
                and name in {"append", "extend", "insert"}
                and _key_read(func.value) in PROSE_KEYS
                and any(_has_text(a) for a in node.args)
            )
            or (
                name == "setdefault"
                and _key_read(node) in PROSE_KEYS
                and any(_has_text(a) for a in node.args[1:])
            )
            or (
                name in {"dict", "update"}
                and any(
                    k.arg in PROSE_KEYS and _has_text(k.value) for k in node.keywords
                )
            )
        ):
            self._add(RESULT_PROSE, node)

    def visit_Dict(self, node: ast.Dict) -> None:
        if self.results:
            for key, value in zip(node.keys, node.values, strict=True):
                if key is not None and _string(key) in PROSE_KEYS and _has_text(value):
                    pair = ast.Dict(keys=[key], values=[value])
                    self._add(RESULT_PROSE, ast.copy_location(pair, key))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(_key_read(target) in PYTHON_NAMES for target in node.targets):
            return
        if (
            self.results
            and any(
                isinstance(t, ast.Subscript) and _key_read(t) in PROSE_KEYS
                for t in node.targets
            )
            and _has_text(node.value)
        ):
            self._add(RESULT_PROSE, node)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if (
            self.results
            and _key_read(node.target) in PROSE_KEYS
            and _has_text(node.value)
        ):
            self._add(RESULT_PROSE, node)
        self.generic_visit(node)


def _has_text(node: ast.AST) -> bool:
    """A text literal, or a list or tuple holding one, also when joined, picked
    by a condition or built by a comprehension."""
    if _is_text(node):
        return True
    if isinstance(node, (ast.List, ast.Tuple)):
        return any(
            _has_text(e.value) if isinstance(e, ast.Starred) else _is_text(e)
            for e in node.elts
        )
    if isinstance(node, ast.IfExp):
        return _has_text(node.body) or _has_text(node.orelse)
    if isinstance(node, ast.BoolOp):
        return any(_has_text(value) for value in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _has_text(node.left) or _has_text(node.right)
    return isinstance(node, (ast.ListComp, ast.GeneratorExp)) and _is_text(node.elt)


def _is_frozen_definition(node: ast.AST) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        _decorator_name(d) == NO_COMPONENT_DECORATOR for d in node.decorator_list
    )


def _frozen_constants(tree: ast.Module, imported: set[str]) -> list[range]:
    """The lines of each module constant that only ``no_component_only``
    functions read, directly or through another such constant, and that no
    file imports by name or reads as an attribute (``imported``)."""
    lines: dict[str, range] = {}
    readers: dict[str, set[str | None]] = {}

    def read(node: ast.AST, reader: str | None) -> None:
        if _is_frozen_definition(node):
            reader = NO_COMPONENT_DECORATOR
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            readers.setdefault(node.id, set()).add(reader)
        for child in ast.iter_child_nodes(node):
            read(child, reader)

    for statement in tree.body:
        name = None
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            name = _key_read(statement.targets[0])
        elif isinstance(statement, ast.AnnAssign):
            name = _key_read(statement.target)
        if name and statement.end_lineno:
            lines[name] = range(statement.lineno, statement.end_lineno + 1)
        read(statement, name)

    frozen = {name for name in lines if readers.get(name) and name not in imported}
    while live := {
        name
        for name in frozen
        if not readers[name] <= frozen | {NO_COMPONENT_DECORATOR}
    }:
        frozen -= live
    return [lines[name] for name in frozen]


def _names_read_from_modules(trees: Iterable[ast.Module]) -> set[str]:
    """The names files import from a module or read as an attribute
    (``module.NAME``): either can be another file's constant."""
    names: set[str] = set()
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
    return names


def in_scope(path: str) -> bool:
    return path.endswith(".py") and path.startswith(CORE_VALUE_TREES)


def scan(
    sources: dict[str, bytes], vocabularies: Vocabularies | None = None
) -> list[Finding]:
    """Every finding in ``sources`` (path to content), sorted."""
    vocabularies = vocabularies or core_vocabularies()
    trees = {
        path: ast.parse(content, path)
        for path, content in sources.items()
        if in_scope(path)
    }
    imported = _names_read_from_modules(trees.values())
    findings: list[Finding] = []
    for path, tree in trees.items():
        scanner = _Scanner(path, vocabularies)
        scanner.docstrings = {
            id(statement.value)
            for statement in ast.walk(tree)
            if isinstance(statement, ast.Expr)
        }
        scanner.visit(tree)
        constants = _frozen_constants(tree, imported)
        findings.extend(
            dataclasses.replace(f, frozen=True)
            if any(f.line in lines for lines in constants)
            else f
            for f in scanner.findings
        )
    return sorted(findings, key=lambda f: (f.path, f.line, f.rule, f.expr))
