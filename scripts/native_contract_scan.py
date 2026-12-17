"""Find handwritten copies of Home Assistant's own rules in the server and
component, and Core data typed by hand in the unit tests.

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
  (``create_validation_error``, or an ``ErrorCode`` among ``REFUSAL_CODES``),
  before or instead of Core's answer.
- ``result-prose``: text written into a result under ``error``, ``warning(s)``,
  ``hint(s)``, ``message`` or ``note(s)``, or as the message of an error the
  server builds; text joined with ``+`` or ``%`` or built with ``.format``
  counts too.
- ``core-test-data``: in the unit tests, a Core error code or exception
  translation key typed by hand and handed to a function of HA-MCP, directly
  or through a ``parametrize`` row the test passes on to it. tests/AGENTS.md:
  data handed straight to a pure helper is got from Core.

Code inside a function marked ``no_component_only`` is scanned too, and its
findings are marked ``frozen``: the routes for installations without the
component are frozen (docs/agents/native-core-contracts.md), so they keep what
they have, but they get nothing new.

Each finding is keyed by its file, the definition around it and its source
expression as ``ast.unparse`` writes it, so formatting does not change the
key but any edit to the expression does.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import json
import pkgutil
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal, NamedTuple

from stand_in_syntax import literal_text  # type: ignore[import-not-found]

_string: Callable[[ast.AST], str | None] = literal_text

type Rule = Literal[
    "core-value", "string-list", "refusal", "result-prose", "core-test-data"
]
CORE_VALUE: Rule = "core-value"
STRING_LIST: Rule = "string-list"
REFUSAL: Rule = "refusal"
RESULT_PROSE: Rule = "result-prose"
CORE_TEST_DATA: Rule = "core-test-data"
RULES: tuple[Rule, ...] = (
    CORE_VALUE,
    STRING_LIST,
    REFUSAL,
    RESULT_PROSE,
    CORE_TEST_DATA,
)

# core-value is scanned across both production trees; the other rules cover
# the code that builds tool results: the tools, the clients and the component.
CORE_VALUE_TREES = ("src/ha_mcp/", "custom_components/ha_mcp_tools/")
# core-test-data: the unit tests, and the imports that name HA-MCP's code.
TEST_DATA_TREES = ("tests/src/unit/",)
HA_MCP_PACKAGES = ("ha_mcp", "custom_components")
TEST_DATA_VOCABULARIES = ("Core error code", "Core exception translation key")
RESULT_TREES = (
    "src/ha_mcp/tools/",
    "src/ha_mcp/client/",
    "custom_components/ha_mcp_tools/",
)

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
ERROR_BUILDERS = frozenset({"create_error_response", "create_validation_error"})
NO_COMPONENT_DECORATOR = "no_component_only"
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
    # entity (its platform), or owns an error's translation. An entity's own
    # domain is left out: tools route on it to pick Core's API for that domain.
    "integration domain": frozenset({"components", "platform", "translation_domain"}),
    # The code of a WebSocket refusal, and the key of Core's own translated
    # exception.
    "Core error code": frozenset({"code", "error_code"}),
    "Core exception translation key": frozenset({"translation_key"}),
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


def _error_codes() -> frozenset[str]:
    """The codes Core's WebSocket API refuses with: ``websocket_api``'s own,
    and the ``ERR_``/``ERROR_`` codes of the integrations' WebSocket and API
    modules (Matter's ``node_not_found``)."""
    const = importlib.import_module("homeassistant.components.websocket_api.const")
    codes = {
        value
        for name, value in vars(const).items()
        if name.startswith("ERR_") and isinstance(value, str)
    }
    components = _components_dir()
    for module in (
        *components.glob("*/websocket_api.py"),
        *components.glob("*/api.py"),
    ):
        for node in ast.parse(module.read_bytes()).body:
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            if (
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and re.fullmatch(r"[a-z][a-z0-9_]*", value.value)
                and any(
                    isinstance(target, ast.Name)
                    and target.id.startswith(("ERR_", "ERROR_"))
                    for target in targets
                )
            ):
                codes.add(value.value)
    return frozenset(codes)


def _components_dir() -> Path:
    """The installed Core's ``homeassistant/components`` directory."""
    components = importlib.import_module("homeassistant.components")
    return Path(next(iter(components.__path__)))


def _exception_translation_keys() -> frozenset[str]:
    """The keys of Core's own translated exceptions (``service_not_found``)."""
    strings = _components_dir() / "homeassistant" / "strings.json"
    return frozenset(json.loads(strings.read_text("utf-8")).get("exceptions", {}))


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
        "Core error code": _error_codes(),
        "Core exception translation key": _exception_translation_keys(),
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
    """A text literal, also when joined (``+``, ``%``) or ``.format``-ted."""
    if _string(node) is not None or isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        return _is_text(node.left) or _is_text(node.right)
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
        and _is_text(node.func.value)
    )


def _key_read(node: ast.AST) -> str | None:
    """The key an expression reads: ``x.key``, ``x["key"]``, ``x.get("key")``
    or a variable of that name."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Subscript):
        return _string(node.slice)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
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
        frozen = not isinstance(node, ast.ClassDef) and any(
            _decorator_name(d) == NO_COMPONENT_DECORATOR for d in node.decorator_list
        )
        self.stack.append(node.name)
        self.frozen += frozen
        if self.results and isinstance(node, ast.ClassDef):
            self._constants(node.body)
        self.generic_visit(node)
        self.frozen -= frozen
        self.stack.pop()

    visit_FunctionDef = _visit_definition
    visit_AsyncFunctionDef = _visit_definition
    visit_ClassDef = _visit_definition

    def visit_Module(self, node: ast.Module) -> None:
        if self.results:
            self._constants(node.body)
        self.generic_visit(node)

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

    # refusal and result-prose

    def visit_Call(self, node: ast.Call) -> None:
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
        if builder == "create_validation_error" or any(
            _error_code(argument) in REFUSAL_CODES for argument in arguments
        ):
            self._add(REFUSAL, node)
            return
        if builder not in ERROR_BUILDERS:
            return
        message = next(
            (k.value for k in node.keywords if k.arg == "message"),
            node.args[1] if len(node.args) > 1 else None,
        )
        if message is not None and _is_text(message):
            self._add(RESULT_PROSE, node)

    def _prose_call(self, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in {"append", "extend", "insert"}
            and _key_read(func.value) in PROSE_KEYS
            and any(_has_text(a) for a in node.args)
        ) or (
            isinstance(func, ast.Name)
            and func.id == "dict"
            and any(k.arg in PROSE_KEYS and _has_text(k.value) for k in node.keywords)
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


def _has_text(node: ast.AST) -> bool:
    """A text literal, or a list or tuple holding one."""
    if _is_text(node):
        return True
    return isinstance(node, (ast.List, ast.Tuple)) and any(
        _is_text(element) for element in node.elts
    )


CALL = "__call__"


def _call_chain(func: ast.expr) -> list[str]:
    """The names a call goes through: ``['m', 'f']`` for ``m.f()``,
    ``['Class', 'method']`` for ``Class(...).method()``,
    ``['Class', '__call__']`` for ``Class(...)(...)``; empty when it starts
    from anything else."""
    parts: list[str] = []
    while not isinstance(func, ast.Name):
        if isinstance(func, ast.Attribute):
            parts.insert(0, func.attr)
            func = func.value
        elif isinstance(func, ast.Call):
            if not parts or parts[0] == CALL:
                # The object a call returned is called itself.
                parts.insert(0, CALL)
            func = func.func
        else:
            return []
    return [func.id, *parts]


def _call_root(func: ast.expr) -> str | None:
    """The name a call starts from: ``f`` in ``f()`` and ``m.f()``."""
    chain = _call_chain(func)
    return chain[0] if chain else None


def _parametrized(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> dict[str, list[ast.expr]]:
    """Each ``pytest.mark.parametrize`` argument name with the values its
    rows give it."""
    values: dict[str, list[ast.expr]] = {}
    for decorator in node.decorator_list:
        if not (
            isinstance(decorator, ast.Call)
            and _decorator_name(decorator.func) == "parametrize"
            and len(decorator.args) >= 2
        ):
            continue
        names_node, rows = decorator.args[0], decorator.args[1]
        names_text = _string(names_node)
        if names_text is not None:
            names = [name.strip() for name in names_text.split(",")]
        elif isinstance(names_node, SEQUENCES):
            names = [_string(element) or "" for element in names_node.elts]
        else:
            continue
        for row in rows.elts if isinstance(rows, SEQUENCES) else []:
            if isinstance(row, ast.Call) and _decorator_name(row.func) == "param":
                cells = row.args
            elif len(names) > 1 and isinstance(row, SEQUENCES):
                cells = row.elts
            else:
                cells = [row]
            for name, cell in zip(names, cells, strict=False):
                values.setdefault(name, []).append(cell)
    return values


def _module_of(path: str) -> str:
    """``src/ha_mcp/tools/x.py`` -> ``ha_mcp.tools.x``; a package's
    ``__init__.py`` names the package."""
    module = path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    return module.removesuffix(".__init__")


class _Parameters(NamedTuple):
    """The positional parameter names of HA-MCP's functions, methods and
    classes (a class: its ``__init__``'s), by module and name, and by name
    alone for a name a package re-exports."""

    by_module: dict[tuple[str, str], list[list[str]]]
    by_name: dict[str, list[list[str]]]
    modules: frozenset[str]


def _positional_parameters(sources: dict[str, bytes]) -> _Parameters:
    """Index HA-MCP's code so a test's positional argument can be matched to
    the parameter it fills."""
    by_module: dict[tuple[str, str], list[list[str]]] = {}
    by_name: dict[str, list[list[str]]] = {}
    modules: set[str] = set()
    for path, content in sources.items():
        if not path.startswith(CORE_VALUE_TREES) or not path.endswith(".py"):
            continue
        module = _module_of(path)
        # The module and every package it sits in.
        parts = module.split(".")
        modules.update(".".join(parts[:n]) for n in range(1, len(parts) + 1))
        for qualname, function in _definitions(ast.parse(content, path).body):
            names = [a.arg for a in (*function.args.posonlyargs, *function.args.args)]
            if names[:1] in (["self"], ["cls"]):
                names = names[1:]
            by_module.setdefault((module, qualname), []).append(names)
            by_name.setdefault(qualname.rpartition(".")[2], []).append(names)
    return _Parameters(by_module, by_name, frozenset(modules))


def _definitions(
    body: list[ast.stmt], owner: str = ""
) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Each function under its owner (``f``, ``Class.method``) and each class
    under its name, with its ``__init__``; a definition under ``if``, ``try``
    or another block keeps the owner around the block."""
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield f"{owner}{node.name}", node
        elif isinstance(node, ast.ClassDef):
            qualname = f"{owner}{node.name}"
            for name, method in _definitions(node.body, f"{qualname}."):
                yield name, method
                if name == f"{qualname}.__init__":
                    yield qualname, method
        else:
            nested: list[ast.stmt] = []
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    nested.append(child)
                elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
                    nested.extend(child.body)
            yield from _definitions(nested, owner)


def _scope(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[list[ast.AST], list[ast.stmt]]:
    """The nodes of a function's own scope, and the functions and classes
    defined in it, whose bodies are scopes of their own."""
    own: list[ast.AST] = []
    nested: list[ast.stmt] = []
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nested.append(child)
        else:
            own.append(child)
            todo.extend(ast.iter_child_nodes(child))
    return own, nested


class _TestDataScanner(ast.NodeVisitor):
    """core-test-data: Core codes a unit test types by hand for HA-MCP's code.

    A literal counts when it reaches a slot named like the key Core keeps the
    code under (``code``, ``error_code``, ``translation_key``): a keyword, a
    dict key, or a positional argument filling a parameter of that name in the
    function the test imports, directly or through a ``parametrize`` row. A
    word that is only text (an exception's message, an option name) is not a
    code."""

    def __init__(
        self, path: str, vocabularies: Vocabularies, parameters: _Parameters
    ) -> None:
        self.path = path
        self.vocabulary = {
            value: name
            for name in TEST_DATA_VOCABULARIES
            for value in vocabularies.enums[name]
        }
        self.slots = frozenset().union(*(ENUM_KEYS[n] for n in TEST_DATA_VOCABULARIES))
        self.parameters = parameters
        # Local name -> (module, name); name is None for an imported module.
        self.imported: dict[str, tuple[str, str | None]] = {}
        self.stack: list[str] = []
        self.reported: set[int] = set()
        self.rows: dict[str, list[ast.expr]] = {}
        self.findings: list[Finding] = []

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if node.level == 0 and module.startswith(HA_MCP_PACKAGES):
            for alias in node.names:
                submodule = f"{module}.{alias.name}"
                self.imported[alias.asname or alias.name] = (
                    (submodule, None)
                    if submodule in self.parameters.modules
                    else (module, alias.name)
                )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name.startswith(HA_MCP_PACKAGES):
                if alias.asname:
                    self.imported[alias.asname] = (alias.name, None)
                else:
                    root = alias.name.split(".")[0]
                    self.imported[root] = (root, None)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Check the calls of one function scope: its own imports count, a
        nested function's do not; a nested function sees the enclosing
        ``parametrize`` rows it closes over."""
        self.stack.append(node.name)
        outer_imports, outer_rows = dict(self.imported), self.rows
        self.rows = {**outer_rows, **_parametrized(node)}
        own, nested = _scope(node)
        for statement in own:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                self.visit(statement)
        for call in own:
            if isinstance(call, ast.Call) and _call_root(call.func) in self.imported:
                for literal in self._call_codes(call, self.rows, frozenset()):
                    self._add(literal, ast.unparse(call.func))
        for definition in nested:
            self.visit(definition)
        self.imported, self.rows = outer_imports, outer_rows
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        """A call outside any function: a table of cases, a module value."""
        if _call_root(node.func) in self.imported:
            for literal in self._call_codes(node, {}, frozenset()):
                self._add(literal, ast.unparse(node.func))
        self.generic_visit(node)

    def _signatures(self, func: ast.expr) -> list[list[str]]:
        """The parameter lists of the HA-MCP function ``func`` calls."""
        chain = _call_chain(func)
        if not chain or chain[0] not in self.imported:
            return []
        module, name = self.imported[chain[0]]
        rest = chain[1:] if name is None else [name, *chain[1:]]
        # ha_mcp.tools.a.f(): walk the modules first, then f or Class.method.
        while rest and f"{module}.{rest[0]}" in self.parameters.modules:
            module = f"{module}.{rest.pop(0)}"
        if not rest:
            return []
        if CALL in rest:
            # Only Class(...)(...) is known: what a method or __call__
            # returns has parameters the scan cannot see.
            if rest[1:] != [CALL]:
                return []
            return self.parameters.by_module.get((module, f"{rest[0]}.{CALL}"), [])
        found = self.parameters.by_module.get((module, ".".join(rest)))
        if found is not None:
            return found
        # Re-exported by a package: only when every definition agrees.
        return self.parameters.by_name.get(rest[-1], [])

    def _fills_slot(self, call: ast.Call, position: int) -> bool:
        """Whether the ``position``-th argument fills a code parameter."""
        signatures = self._signatures(call.func)
        return bool(signatures) and all(
            position < len(names) and names[position] in self.slots
            for names in signatures
        )

    def _call_codes(
        self,
        call: ast.Call,
        rows: dict[str, list[ast.expr]],
        expanding: frozenset[str],
    ) -> Iterator[ast.expr]:
        for position, argument in enumerate(call.args):
            slot = self._fills_slot(call, position)
            yield from self._codes(argument, slot, rows, expanding)
        for keyword in call.keywords:
            slot = keyword.arg in self.slots
            yield from self._codes(keyword.value, slot, rows, expanding)

    def _codes(
        self,
        node: ast.expr,
        slot: bool,
        rows: dict[str, list[ast.expr]],
        expanding: frozenset[str],
    ) -> Iterator[ast.expr]:
        """The Core codes ``node`` puts in a code slot. ``expanding`` holds the
        parametrize names being read, so a row that names its own argument
        (a module value of the same name) ends."""
        if slot and _string(node) in self.vocabulary:
            yield node
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                in_slot = key is not None and _string(key) in self.slots
                yield from self._codes(value, in_slot, rows, expanding)
        elif isinstance(node, SEQUENCES):
            for element in node.elts:
                yield from self._codes(element, slot, rows, expanding)
        elif isinstance(node, ast.Name) and node.id not in expanding:
            for cell in rows.get(node.id, []):
                yield from self._codes(cell, slot, rows, expanding | {node.id})
        elif isinstance(node, ast.Call):
            yield from self._dict_codes(node, rows, expanding)

    def _dict_codes(
        self,
        call: ast.Call,
        rows: dict[str, list[ast.expr]],
        expanding: frozenset[str],
    ) -> Iterator[ast.expr]:
        """``dict(code=...)`` is a payload; any other call is HA-MCP's, checked
        on its own, or makes something else of its arguments (``str()``)."""
        if _decorator_name(call.func) != "dict":
            return
        for keyword in call.keywords:
            slot = keyword.arg in self.slots
            yield from self._codes(keyword.value, slot, rows, expanding)
        for argument in call.args:
            yield from self._codes(argument, False, rows, expanding)

    def _add(self, literal: ast.expr, callee: str) -> None:
        if id(literal) in self.reported:
            return
        self.reported.add(id(literal))
        value = _string(literal) or ""
        self.findings.append(
            Finding(
                path=self.path,
                rule=CORE_TEST_DATA,
                symbol=".".join(self.stack) or "<module>",
                expr=ast.unparse(literal),
                line=literal.lineno,
                detail=f"a {self.vocabulary[value]} handed to {callee}",
            )
        )


def in_scope(path: str) -> bool:
    return path.endswith(".py") and path.startswith(
        (*CORE_VALUE_TREES, *TEST_DATA_TREES)
    )


def scan(
    sources: dict[str, bytes], vocabularies: Vocabularies | None = None
) -> list[Finding]:
    """Every finding in ``sources`` (path to content), sorted."""
    vocabularies = vocabularies or core_vocabularies()
    parameters = _positional_parameters(sources)
    findings: list[Finding] = []
    for path, content in sorted(sources.items()):
        if not in_scope(path):
            continue
        scanner: _Scanner | _TestDataScanner = (
            _TestDataScanner(path, vocabularies, parameters)
            if path.startswith(TEST_DATA_TREES)
            else _Scanner(path, vocabularies)
        )
        scanner.visit(ast.parse(content, path))
        findings.extend(scanner.findings)
    return sorted(findings, key=lambda f: (f.path, f.line, f.rule, f.expr))
