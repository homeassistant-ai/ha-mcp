"""Tests for Python expression sandbox."""

from typing import Any

import pytest

from ha_mcp.utils.python_sandbox import (
    EXECUTION_ERROR_TEXT_LIMIT,
    SAFE_BUILTINS,
    SAFE_METHODS,
    PythonSandboxError,
    PythonSandboxExecutionError,
    PythonSandboxValidationError,
    format_sandbox_error,
    get_security_documentation,
    safe_execute,
    safe_execute_expression,
    validate_expression,
)


class TestValidateExpression:
    """Test expression validation."""

    def test_simple_assignment(self) -> None:
        """Test simple dictionary assignment."""
        expr = "config['views'][0]['icon'] = 'mdi:lamp'"
        valid, error = validate_expression(expr)
        assert valid is True
        assert error == ""

    def test_list_append(self) -> None:
        """Test list append method."""
        expr = "config['views'][0]['cards'].append({'type': 'button'})"
        valid, error = validate_expression(expr)
        assert valid is True

    def test_deletion(self) -> None:
        """Test deletion operation."""
        expr = "del config['views'][0]['cards'][2]"
        valid, error = validate_expression(expr)
        assert valid is True

    def test_loop_with_conditional(self) -> None:
        """Test for loop with conditional."""
        expr = """
for view in config['views']:
    for card in view.get('cards', []):
        if 'light' in card.get('entity', ''):
            card['icon'] = 'mdi:lightbulb'
"""
        valid, error = validate_expression(expr)
        assert valid is True

    def test_while_loop_rejected(self) -> None:
        """Regression for issue #1461: while loops can hang in-process exec."""
        expr = """
while True:
    pass
"""
        valid, error = validate_expression(expr)
        assert valid is False
        assert "While" in error
        assert "for-loop" in error

    def test_list_comprehension(self) -> None:
        """Test list comprehension."""
        expr = "config['entities'] = [e for e in config.get('entities', []) if 'light' in e]"
        valid, error = validate_expression(expr)
        assert valid is True


_METHOD_TYPES = {"List methods": list, "Dict methods": dict, "String methods": str}


class TestSecurityDocumentation:
    """Test sandbox documentation shown to agents."""

    def test_while_loop_not_documented_as_allowed(self) -> None:
        docs = get_security_documentation()
        allowed_section = docs.split("FORBIDDEN:", 1)[0]

        assert "while" not in allowed_section.lower()
        assert "- Loops: for, if/else, pass, break, continue" in docs

    @staticmethod
    def _documented(*labels: str) -> set[str]:
        """The names the description lists under the given entry labels.

        Only those labels are read: a new method entry needs adding to
        `_METHOD_TYPES` with its type, any other new entry to the caller's list.
        """
        # Indented lines continue the entry above them.
        entries = get_security_documentation().replace("\n  ", " ").splitlines()
        names: set[str] = set()
        for entry in entries:
            label, sep, listed = entry.partition(": ")
            if sep and label.removeprefix("- ") in labels:
                names.update(name.strip() for name in listed.split(","))
        return names

    def test_documented_methods_match_enforced_allowlist(self) -> None:
        """Agents avoid allowed methods the description omits, and hit
        rejections for ones it lists but the validator refuses (#2902)."""
        documented = self._documented(*_METHOD_TYPES)

        assert documented == SAFE_METHODS

    @pytest.mark.parametrize(("label", "receiver"), _METHOD_TYPES.items())
    def test_each_method_entry_lists_its_types_allowed_methods(
        self, label: str, receiver: type
    ) -> None:
        """The validator matches method names only, so a method listed under
        the wrong type passes validation and then fails on the receiver, and
        an agent reading one entry skips an allowed method it leaves out."""
        allowed = {m for m in SAFE_METHODS if hasattr(receiver, m)}

        assert self._documented(label) == allowed

    def test_documented_builtins_match_exposed_builtins(self) -> None:
        """Agents avoid builtins the description omits, and hit NameErrors
        for ones it lists but the sandbox does not expose."""
        assert self._documented("Safe builtins") == set(SAFE_BUILTINS)


class TestUnaryOperators:
    """Regression tests for issue #1115 — negative numbers in expressions."""

    def test_negative_number_literal(self) -> None:
        valid, error = validate_expression("x = -1")
        assert valid is True, error

    def test_unary_plus_literal(self) -> None:
        valid, error = validate_expression("x = +1")
        assert valid is True, error

    def test_bitwise_invert(self) -> None:
        valid, error = validate_expression("x = ~1")
        assert valid is True, error

    def test_negative_in_dict_value(self) -> None:
        expr = 'config["views"][0]["min"] = -10'
        valid, error = validate_expression(expr)
        assert valid is True, error

    def test_dashboard_view_with_negative_axis_range(self) -> None:
        """Reproduces issue #1115: appending a card with a negative gauge min."""
        config: dict[str, Any] = {"views": [{"cards": []}]}
        expr = (
            'config["views"][0]["cards"].append('
            '{"type": "gauge", "entity": "sensor.power", "min": -5000, "max": 5000})'
        )
        result = safe_execute(expr, config)
        assert result["views"][0]["cards"][0]["min"] == -5000

    def test_negation_in_arithmetic(self) -> None:
        config = {"value": 5}
        expr = 'config["value"] = -config["value"]'
        result = safe_execute(expr, config)
        assert result["value"] == -5


class TestSafeNodes1159:
    """Regression tests for issue #1159 — safe AST nodes that were over-restricted.

    The sandbox is documented as a sanity-check whitelist (not a security
    boundary), so missing pure-AST nodes cause spurious rejections of
    legitimate Python idioms. These tests pin the gap shut.
    """

    def test_pass_statement(self) -> None:
        """`pass` is a no-op; rejecting it forced agents to invent dummy expressions."""
        expr = """
for view in config['views']:
    if view.get('path') == 'skip-me':
        pass
"""
        valid, error = validate_expression(expr)
        assert valid is True, error

    def test_generator_expression_executes(self) -> None:
        """`sum(x for x in ...)` validates AND runs."""
        config = {
            "views": [{"cards": [{"type": "tile"}, {"type": "btn"}, {"type": "tile"}]}]
        }
        expr = "config['count'] = sum(1 for c in config['views'][0]['cards'] if c.get('type') == 'tile')"
        result = safe_execute(expr, config)
        assert result["count"] == 2

    def test_ternary_expression_executes(self) -> None:
        """`x if c else y` validates AND runs."""
        config = {"state": "on"}
        expr = "config['icon'] = 'mdi:on' if config.get('state') == 'on' else 'mdi:off'"
        result = safe_execute(expr, config)
        assert result["icon"] == "mdi:on"

    def test_keyword_argument_in_call_executes(self) -> None:
        """`sorted(..., key=len, reverse=True)` validates AND runs (sorted/len are safe builtins)."""
        config = {"items": ["aaa", "b", "cc"]}
        expr = "config['items'] = sorted(config['items'], key=len, reverse=True)"
        result = safe_execute(expr, config)
        assert result["items"] == ["aaa", "cc", "b"]

    def test_starred_unpacking_in_list_executes(self) -> None:
        """`[*existing, new]` validates AND runs."""
        config = {"cards": [{"type": "a"}, {"type": "b"}]}
        expr = "config['cards'] = [*config['cards'], {'type': 'c'}]"
        result = safe_execute(expr, config)
        assert [c["type"] for c in result["cards"]] == ["a", "b", "c"]

    def test_dict_double_star_unpacking_executes(self) -> None:
        """`{**existing, 'k': v}` validates AND runs (Dict node, not Starred)."""
        config = {"view": {"icon": "old", "title": "Home"}}
        expr = "config['view'] = {**config['view'], 'icon': 'mdi:home'}"
        result = safe_execute(expr, config)
        assert result["view"] == {"icon": "mdi:home", "title": "Home"}

    def test_slice_expression_executes(self) -> None:
        """`list[:N]` validates AND runs."""
        config = {"cards": list(range(10))}
        expr = "config['cards'] = config['cards'][:5]"
        result = safe_execute(expr, config)
        assert result["cards"] == [0, 1, 2, 3, 4]

    def test_slice_with_step_executes(self) -> None:
        """`list[::2]` — slice with step (uses ast.Slice with step field)."""
        config = {"cards": list(range(10))}
        expr = "config['cards'] = config['cards'][::2]"
        result = safe_execute(expr, config)
        assert result["cards"] == [0, 2, 4, 6, 8]

    def test_lambda_as_kwarg_executes(self) -> None:
        """`sorted(..., key=lambda x: ...)` — the canonical lambda use case.

        Previously broken: ast.Lambda was whitelisted but the ast.arguments
        / ast.arg structure nodes inside it were not, so any lambda failed
        validation despite the comment "Lambda (for comprehensions)" claiming
        otherwise.
        """
        config = {"items": [{"n": 3}, {"n": 1}, {"n": 2}]}
        expr = "config['items'] = sorted(config['items'], key=lambda x: x['n'])"
        result = safe_execute(expr, config)
        assert [i["n"] for i in result["items"]] == [1, 2, 3]

    @pytest.mark.parametrize(
        "expr",
        [
            "wanted = 'b'\nconfig['hit'] = any(i == wanted for i in config['ids'])",
            "config['hit'] = min(config['ids'], key=lambda i: config['order'][i]) == 'b'",
        ],
        ids=["generator-reads-a-variable", "lambda-reads-config"],
    )
    def test_a_nested_scope_sees_config_and_earlier_variables(self, expr: str) -> None:
        """The transform is refused with a NameError for a name it just set."""
        result = safe_execute(expr, {"ids": ["a", "b"], "order": {"a": 2, "b": 1}})
        assert result["hit"] is True

    def test_fstring_executes(self) -> None:
        """f-strings (`ast.JoinedStr` / `ast.FormattedValue`) — common in
        transform expressions like setting `name = f"{prefix}_thing"`."""
        config = {"prefix": "lr", "card": {}}
        expr = "config['card']['entity'] = f\"light.{config['prefix']}_main\""
        result = safe_execute(expr, config)
        assert result["card"]["entity"] == "light.lr_main"

    def test_fstring_with_format_spec_executes(self) -> None:
        """f-strings with format specifiers exercise the FormattedValue node fully."""
        config = {"score": 7.5, "card": {}}
        expr = "config['card']['label'] = f\"{config['score']:.1f}/10\""
        result = safe_execute(expr, config)
        assert result["card"]["label"] == "7.5/10"

    def test_match_statement_rejection_suggests_if_elif_else(self) -> None:
        """A rejected ``match`` statement names the rewrite an agent can use."""
        valid, error = validate_expression(
            "match config['mode']:\n    case 'a':\n        config['x'] = 1"
        )

        assert valid is False
        assert "Match" in error
        assert "if/elif/else" in error

    def test_compositional_pattern_executes(self) -> None:
        """Realistic agent code: ternary inside a comprehension, kwarg call,
        starred unpacking — all in one transform."""
        config = {
            "cards": [
                {"name": "a", "score": 3},
                {"name": "b", "score": 1},
                {"name": "c", "score": 2},
            ],
            "extras": [{"name": "z", "score": 99}],
        }
        # Sort by score (kwarg call), pick top 2 (slice), tag each (ternary
        # inside comprehension), then unpack with extras (starred).
        expr = """
top = sorted(config['cards'], key=lambda c: c['score'], reverse=True)[:2]
config['cards'] = [
    {**c, 'tier': 'gold' if c['score'] >= 3 else 'silver'}
    for c in top
]
config['cards'] = [*config['cards'], *config['extras']]
"""
        result = safe_execute(expr, config)
        names = [c["name"] for c in result["cards"]]
        assert names == ["a", "c", "z"]
        tiers = [c.get("tier") for c in result["cards"]]
        assert tiers == ["gold", "silver", None]

    def test_reporter_pattern_executes(self) -> None:
        """End-to-end: reconstruct cards list with conditional skip via `pass`.

        This is the exact shape of the transform from issue #1159 — pass branch
        inside an if inside a loop. Now executes and produces the expected result.
        """
        config = {
            "views": [
                {
                    "path": "home",
                    "cards": [
                        {"type": "tile", "name": "keep-1"},
                        {"type": "tile", "name": "drop"},
                        {"type": "tile", "name": "keep-2"},
                    ],
                }
            ]
        }
        expr = """
new_cards = []
for card in config['views'][0]['cards']:
    if card.get('name') == 'drop':
        pass
    else:
        new_cards.append(card)
config['views'][0]['cards'] = new_cards
"""
        result = safe_execute(expr, config)
        names = [c["name"] for c in result["views"][0]["cards"]]
        assert names == ["keep-1", "keep-2"]


class TestErrorSuggestions1159:
    """Issue #1159 — node-rejection errors should hint at the right alternative."""

    def test_try_block_includes_hint(self) -> None:
        """try/except is rejected with the exact mapped hint."""
        expr = "try:\n    config['x'] = 1\nexcept Exception:\n    config['x'] = 0"
        valid, error = validate_expression(expr)
        assert valid is False
        assert error == (
            "Forbidden node type: Try — "
            "validate inputs with isinstance/in/.get() instead of try/except"
        )

    def test_function_def_includes_hint(self) -> None:
        """Function definitions are rejected with the exact mapped hint."""
        expr = "def helper():\n    return 1"
        valid, error = validate_expression(expr)
        assert valid is False
        assert error == (
            "Forbidden node type: FunctionDef — "
            "use a list comprehension or inline the logic"
        )

    def test_match_statement_includes_hint(self) -> None:
        """match/case (3.10+) is rejected with the mapped hint."""
        expr = "match config:\n    case _:\n        config['x'] = 1"
        valid, error = validate_expression(expr)
        assert valid is False
        assert error == (
            "Forbidden node type: Match — "
            "use if/elif/else or a dict lookup instead of match/case"
        )

    def test_unmapped_node_falls_back_to_generic(self) -> None:
        """Nodes without a mapped suggestion produce a bare 'Forbidden node type: X'.

        ``raise`` is a deliberately unmapped node — it isn't in SAFE_NODES
        and intentionally has no recovery hint (raising in transforms is
        nonsense; the right fix is to not raise at all). Picking a node
        that's structurally unfit for any hint keeps the test stable as
        new hints get added.
        """
        expr = "raise ValueError('nope')"
        valid, error = validate_expression(expr)
        assert valid is False
        assert error == "Forbidden node type: Raise"


class TestBlockedOperations:
    """Test that dangerous operations are blocked."""

    def test_block_import(self) -> None:
        """Test that imports are blocked."""
        expr = "import os"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "import" in error.lower()

    def test_block_from_import(self) -> None:
        """Test that from imports are blocked."""
        expr = "from os import system"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "import" in error.lower()

    def test_block_dunder_import(self) -> None:
        """Test that __import__ is blocked."""
        expr = "__import__('os')"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "import" in error.lower() or "forbidden" in error.lower()

    def test_block_open(self) -> None:
        """Test that open() is blocked."""
        expr = "open('/etc/passwd')"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "open" in error.lower()

    def test_block_eval(self) -> None:
        """Test that eval is blocked."""
        expr = "eval('print(1)')"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "eval" in error.lower()

    def test_block_exec(self) -> None:
        """Test that exec is blocked."""
        expr = "exec('import os')"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "exec" in error.lower()

    def test_block_dunder_class(self) -> None:
        """Test that __class__ access is blocked."""
        expr = "config.__class__"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "dunder" in error.lower() or "__class__" in error

    def test_block_dunder_bases(self) -> None:
        """Test that __bases__ access is blocked."""
        expr = "().__class__.__bases__[0]"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "dunder" in error.lower()

    def test_block_function_def(self) -> None:
        """Test that function definitions are blocked."""
        expr = "def evil(): pass"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "function" in error.lower()

    def test_block_class_def(self) -> None:
        """Test that class definitions are blocked."""
        expr = "class Evil: pass"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "class" in error.lower()

    def test_block_forbidden_method(self) -> None:
        """Test that non-whitelisted methods are blocked."""
        expr = "config.some_random_method()"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "method" in error.lower()

    def test_key_written_as_attribute_is_refused_with_the_key_form(self) -> None:
        """An agent that writes `config.alias` for a key gets a runtime
        AttributeError that does not say how to read the key."""
        valid, error = validate_expression("config['title'] = config.alias")

        assert valid is False
        assert "['alias']" in error

    def test_sorting_by_an_uncalled_string_method_still_works(self) -> None:
        """Refusing every uncalled attribute would break a case-insensitive
        sort, which names the method without calling it."""
        config = {"aliases": ["B", "a"]}

        result = safe_execute(
            "config['aliases'] = sorted(config['aliases'], key=str.casefold)", config
        )

        assert result == {"aliases": ["a", "B"]}

    def test_block_subscript_call(self) -> None:
        """Test that calls on subscript results are blocked."""
        expr = "config['fn']()"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "Subscript" in error

    def test_block_chained_call(self) -> None:
        """Test that calls on method results are blocked."""
        expr = "config.get('fn')()"
        valid, error = validate_expression(expr)
        assert valid is False
        assert "Call" in error


class TestReplaceMethod:
    """``str.replace`` is in the safe whitelist — pure, side-effect-free."""

    def test_replace_validates(self) -> None:
        valid, error = validate_expression(
            "config['views'][0]['cards'][0]['content'] = "
            "config['views'][0]['cards'][0]['content'].replace('\\\\', '')"
        )
        assert valid is True, error

    def test_replace_executes(self) -> None:
        config = {"views": [{"cards": [{"content": "a\\b\\c"}]}]}
        expr = (
            "config['views'][0]['cards'][0]['content'] = "
            "config['views'][0]['cards'][0]['content'].replace('\\\\', '')"
        )
        result = safe_execute(expr, config)
        assert result["views"][0]["cards"][0]["content"] == "abc"


class TestOneEndedTrimMethods:
    """#2902: trimming one end of a string was rejected while ``strip`` passed."""

    @pytest.mark.parametrize(
        ("alias", "call", "expected"),
        [
            # The reporter's pattern: drop the full stop, then the space before it.
            ("Kitchen lights .", ".rstrip('.').rstrip()", "Kitchen lights"),
            ("  Kitchen lights", ".lstrip()", "Kitchen lights"),
            ("Kitchen lights.", ".removesuffix('.')", "Kitchen lights"),
            ("Old: Kitchen lights", ".removeprefix('Old: ')", "Kitchen lights"),
        ],
    )
    def test_trimming_one_end_of_alias_is_allowed(
        self, alias: str, call: str, expected: str
    ) -> None:
        result = safe_execute(
            f"config['alias'] = config['alias']{call}", {"alias": alias}
        )
        assert result["alias"] == expected


class TestSafeExecute:
    """Test safe execution of expressions."""

    def test_simple_update(self) -> None:
        """Test simple dictionary update."""
        config = {"views": [{"icon": "old"}]}
        expr = "config['views'][0]['icon'] = 'new'"
        result = safe_execute(expr, config)
        assert result["views"][0]["icon"] == "new"

    def test_list_append(self) -> None:
        """Test list append."""
        config: dict[str, Any] = {"views": [{"cards": []}]}
        expr = "config['views'][0]['cards'].append({'type': 'button'})"
        result = safe_execute(expr, config)
        assert len(result["views"][0]["cards"]) == 1
        assert result["views"][0]["cards"][0]["type"] == "button"

    def test_deletion(self) -> None:
        """Test deletion."""
        config = {"views": [{"cards": [1, 2, 3]}]}
        expr = "del config['views'][0]['cards'][1]"
        result = safe_execute(expr, config)
        assert result["views"][0]["cards"] == [1, 3]

    def test_pattern_update(self) -> None:
        """Test pattern-based update with loop."""
        config = {
            "views": [
                {
                    "cards": [
                        {"entity": "light.living_room", "icon": "old"},
                        {"entity": "light.bedroom", "icon": "old"},
                        {"entity": "climate.thermostat", "icon": "old"},
                    ]
                }
            ]
        }
        expr = """
for card in config['views'][0]['cards']:
    if 'light' in card.get('entity', ''):
        card['icon'] = 'mdi:lightbulb'
"""
        result = safe_execute(expr, config)
        assert result["views"][0]["cards"][0]["icon"] == "mdi:lightbulb"
        assert result["views"][0]["cards"][1]["icon"] == "mdi:lightbulb"
        assert result["views"][0]["cards"][2]["icon"] == "old"  # Not a light

    def test_blocked_expression_raises(self) -> None:
        """Test that blocked expressions raise PythonSandboxValidationError."""
        config: dict[str, Any] = {}
        expr = "import os"
        with pytest.raises(PythonSandboxValidationError):
            safe_execute(expr, config)

    def test_execution_error_raises(self) -> None:
        """Test that execution errors are caught."""
        config: dict[str, Any] = {}
        expr = "config['nonexistent']['key'] = 'value'"
        with pytest.raises(PythonSandboxExecutionError):
            safe_execute(expr, config)


class TestSafeExecuteExpression:
    """Tests for the generalized safe_execute_expression."""

    def test_custom_variable_name(self) -> None:
        """Supports arbitrary variable names, not just 'config'."""
        expr = "response = [x for x in response if x > 1]"
        result = safe_execute_expression(expr, {"response": [1, 2, 3]}, "response")
        assert result == [2, 3]

    def test_reassignment_returns_new_object(self) -> None:
        """Reassignment inside the expression is reflected in the return value.

        The old safe_execute semantics returned the original reference, which
        silently dropped reassigned values. safe_execute_expression returns
        the post-execution binding, so `response = [...]` works.
        """
        expr = "response = {'filtered': True}"
        result = safe_execute_expression(expr, {"response": {}}, "response")
        assert result == {"filtered": True}

    def test_in_place_mutation(self) -> None:
        """In-place mutations on mutable values are returned as expected."""
        original = [1, 2, 3]
        expr = "response.append(4)"
        result = safe_execute_expression(expr, {"response": original}, "response")
        assert result == [1, 2, 3, 4]
        assert original == [1, 2, 3, 4]  # same reference, mutated

    def test_missing_result_key_raises(self) -> None:
        """If result_key is not in variables, raise PythonSandboxValidationError up front."""
        with pytest.raises(PythonSandboxValidationError, match="result_key"):
            safe_execute_expression("response = 1", {"other": 1}, "response")

    def test_validation_failure_raises(self) -> None:
        """Invalid expressions raise PythonSandboxValidationError."""
        with pytest.raises(PythonSandboxValidationError):
            safe_execute_expression("import os", {"response": None}, "response")

    def test_execution_error_raises(self) -> None:
        """Runtime errors raise PythonSandboxExecutionError."""
        with pytest.raises(PythonSandboxExecutionError):
            safe_execute_expression(
                "response['missing']['key'] = 1",
                {"response": {}},
                "response",
            )

    def test_mixed_shape_list_with_isinstance(self) -> None:
        """Transforms handle heterogeneous list[dict | str] using isinstance.

        The WebSocket message list is intentionally heterogeneous (parsed JSON
        dicts interleaved with raw ANSI-stripped strings). Agents need
        isinstance/str to reason about the shape — both are in the minimal
        safe-builtins set.
        """
        messages = [
            {"level": "INFO", "text": "Starting"},
            "raw text line",
            {"level": "ERROR", "text": "Boom"},
            "another raw line",
        ]
        expr = (
            "response = [m for m in response "
            "if isinstance(m, dict) and m.get('level') == 'ERROR']"
        )
        result = safe_execute_expression(expr, {"response": messages}, "response")
        assert result == [{"level": "ERROR", "text": "Boom"}]

    def test_str_coercion_available(self) -> None:
        """str() is in the safe builtins for text-content matching."""
        messages = [{"level": "ERROR"}, "plain string", 42]
        expr = "response = [m for m in response if 'ERROR' in str(m)]"
        result = safe_execute_expression(expr, {"response": messages}, "response")
        assert result == [{"level": "ERROR"}]

    def test_builtins_do_not_include_open(self) -> None:
        """Dangerous builtins like open remain blocked at AST validation."""
        with pytest.raises(PythonSandboxValidationError):
            safe_execute_expression(
                "open('/etc/passwd')", {"response": None}, "response"
            )

    def test_builtins_do_not_include_getattr(self) -> None:
        """getattr remains blocked at AST validation."""
        with pytest.raises(PythonSandboxValidationError):
            safe_execute_expression(
                "getattr(response, '__class__')",
                {"response": []},
                "response",
            )

    def test_safe_execute_wrapper_still_works(self) -> None:
        """safe_execute should remain backward-compatible with existing callers."""
        config = {"views": [{"icon": "old"}]}
        result = safe_execute("config['views'][0]['icon'] = 'new'", config)
        assert result["views"][0]["icon"] == "new"


class TestSandboxErrorSubclasses:
    """Issue #1159 — distinguish validation-time vs runtime sandbox failures.

    Both subclasses inherit ``PythonSandboxError`` so any pre-existing
    ``except PythonSandboxError`` block still catches them; but new code
    can branch on the subclass to give the user the right suggestion.
    """

    def test_subclasses_inherit_base(self) -> None:
        """Backward compat: callers catching the base class still work."""
        assert issubclass(PythonSandboxValidationError, PythonSandboxError)
        assert issubclass(PythonSandboxExecutionError, PythonSandboxError)

    def test_validation_error_is_distinct_from_execution_error(self) -> None:
        """A validation failure should not match an execution-error catcher."""
        with pytest.raises(PythonSandboxValidationError):
            safe_execute("import os", {})
        # And the execution-error class shouldn't catch a validation failure.
        try:
            safe_execute("import os", {})
        except PythonSandboxExecutionError:
            pytest.fail("validation error matched PythonSandboxExecutionError")
        except PythonSandboxValidationError:
            pass  # Expected: the validation error is caught here, not above.

    def test_execution_error_is_distinct_from_validation_error(self) -> None:
        """A runtime failure should not match a validation-error catcher."""
        with pytest.raises(PythonSandboxExecutionError):
            safe_execute("config['nope']['x'] = 1", {})
        try:
            safe_execute("config['nope']['x'] = 1", {})
        except PythonSandboxValidationError:
            pytest.fail("execution error matched PythonSandboxValidationError")
        except PythonSandboxExecutionError:
            pass  # Expected: the execution error is caught here, not above.

    def test_execution_error_truncates_long_exception_text(self) -> None:
        """Runtime exception text is capped so embedded config/data isn't pasted whole.

        HA dashboards/automations may carry tokens or device IDs that get
        reflected back in KeyError messages; without truncation those would
        reach the caller verbatim. Asserts on the constant + cap rather than
        the literal sentinel so the test survives a sentinel change.
        """
        long_key = "x" * 1000
        # KeyError on a missing key embeds the key (repr'd) in its str().
        expr = f"config[{long_key!r}]"
        with pytest.raises(PythonSandboxExecutionError) as exc_info:
            safe_execute(expr, {})
        text = str(exc_info.value)
        assert len(text) <= EXECUTION_ERROR_TEXT_LIMIT, (
            f"runtime error text not truncated: {len(text)} chars"
        )
        # Without truncation the message would include the full 1000-char key
        # plus the KeyError/repr framing — we want strict evidence that
        # nothing close to that survived.
        assert len(text) < len(long_key)

    def test_memory_error_propagates(self) -> None:
        """Resource-exhaustion errors must not be reframed as user-input failures.

        MemoryError / RecursionError from exec() aren't transform-syntax
        issues the agent can fix by trying again — they're infrastructure
        signals the host needs to handle. Wrapping them in
        PythonSandboxExecutionError with "verify keys/types" suggestions
        would mislead.
        """
        from unittest.mock import patch

        for infra_exc in (MemoryError("oom"), RecursionError("too deep")):
            with (
                patch(
                    "ha_mcp.utils.python_sandbox.exec",
                    side_effect=infra_exc,
                ),
                pytest.raises(type(infra_exc)),
            ):
                safe_execute_expression("response = 1", {"response": 0}, "response")


class TestBuiltinsIsolation:
    """Regression tests for GHSA-6w5w-h7g8-gm26."""

    @pytest.mark.parametrize(
        ("name", "expr"),
        [
            ("__builtins__", "config['x'] = __builtins__"),
            ("__name__", "config['x'] = __name__"),
            ("__doc__", "config['x'] = __doc__"),
            ("__builtins__", "__builtins__ = {}"),
            ("__name__", "__name__ = 'x'"),
            ("__doc__", "__doc__ = 'x'"),
            ("__builtins__", "del __builtins__"),
            ("__name__", "del __name__"),
            ("__doc__", "del __doc__"),
        ],
    )
    def test_direct_interpreter_internal_names_rejected(
        self, name: str, expr: str
    ) -> None:
        valid, error = validate_expression(expr)

        assert valid is False
        assert name in error
        assert "interpreter internals" in error

    def test_subsequent_real_execution_sees_pristine_builtins(self) -> None:
        """After a per-call copy is mutated, real executions still resolve
        len/range/etc. from the unmodified SAFE_BUILTINS source — guards
        against a shallow-copy regression.
        """
        result = safe_execute_expression(
            "response = len(items)",
            {"items": [1, 2, 3], "response": 0},
            "response",
        )
        assert result == 3

    def test_builtin_replacement_does_not_persist_between_executions(self) -> None:
        from unittest.mock import patch

        original_builtins = dict(SAFE_BUILTINS)
        mutated_builtins = None

        def mutate_execution_builtins(_expr: str, namespace: dict[str, Any]) -> None:
            nonlocal mutated_builtins
            mutated_builtins = namespace["__builtins__"]
            mutated_builtins["len"] = lambda value: 999

        try:
            with patch("ha_mcp.utils.python_sandbox.exec", mutate_execution_builtins):
                safe_execute_expression(
                    "response = response", {"response": []}, "response"
                )
        finally:
            SAFE_BUILTINS.clear()
            SAFE_BUILTINS.update(original_builtins)

        assert mutated_builtins is not None
        assert mutated_builtins is not SAFE_BUILTINS
        assert mutated_builtins["len"] is not len
        assert SAFE_BUILTINS["len"] is len


class TestFormatSandboxError:
    """Issue #1159 — caller-facing helper that picks message + suggestions
    based on the exception subclass."""

    def test_validation_error_suggestions_point_at_syntax(self) -> None:
        err = PythonSandboxValidationError("Forbidden node type: Try")
        message, suggestions = format_sandbox_error(err, "try: pass\nexcept: pass")
        assert message.startswith("Expression validation failed:")
        assert any("syntax" in s.lower() for s in suggestions)
        assert any("allowed operations" in s.lower() for s in suggestions)
        # Negative: the backslash-escape hint must NOT surface on
        # validation errors whose message lacks the line-continuation
        # phrase — guards against a future substring broadening
        # (e.g. ``"continuation"``) silently misfiring on unrelated
        # syntax errors.
        assert not any("backslash" in s.lower() for s in suggestions)

    def test_execution_error_suggestions_point_at_data(self) -> None:
        err = PythonSandboxExecutionError("KeyError: 'foo'")
        message, suggestions = format_sandbox_error(err, "config['foo']['bar'] = 1")
        assert message.startswith("Expression raised at runtime:")
        # Should NOT advise the user to fix syntax — the syntax was fine.
        assert not any("syntax" in s.lower() for s in suggestions)
        assert any(
            "key" in s.lower() or ".get" in s.lower() or "type" in s.lower()
            for s in suggestions
        )

    def test_expression_preview_truncates_long_input(self) -> None:
        long_expr = "config['x'] = " + ("'a' + " * 50) + "'end'"
        err = PythonSandboxExecutionError("boom")
        _, suggestions = format_sandbox_error(err, long_expr)
        preview = next(s for s in suggestions if s.startswith("Expression:"))
        assert preview.endswith("...")
        # Body of the preview (after "Expression: ") is exactly 100 chars + "..."
        assert len(preview) <= len("Expression: ") + 103

    def test_plain_base_error_falls_back_to_validation_form(self) -> None:
        """A bare PythonSandboxError (no subclass) should not look like a runtime failure."""
        err = PythonSandboxError("legacy")
        message, suggestions = format_sandbox_error(err, "x = 1")
        assert message.startswith("Expression validation failed:")
        assert any("syntax" in s.lower() for s in suggestions)

    def test_default_variable_name_omits_target_hint(self) -> None:
        """The default `config` callers don't get a redundant variable-name hint."""
        err = PythonSandboxValidationError("Forbidden node type: Try")
        _, suggestions = format_sandbox_error(err, "try: pass\nexcept: pass")
        assert not any("Operate on the" in s and "variable" in s for s in suggestions)

    def test_non_default_variable_name_prepends_hint(self) -> None:
        """A non-`config` caller (e.g. addons with `response`) gets a leading
        'Operate on the `<name>` variable' suggestion so the agent knows what
        to mutate."""
        err = PythonSandboxExecutionError("KeyError: 'foo'")
        _, suggestions = format_sandbox_error(
            err, "response['foo']", variable_name="response"
        )
        assert suggestions[0] == (
            "Operate on the `response` variable (in-place or reassign)"
        )

    def test_line_continuation_error_gets_specific_hint(self) -> None:
        """A backslash-escape mistake outside string literals produces a
        targeted hint that comes BEFORE the generic 'Check expression
        syntax' so the agent recovers on the first retry instead of
        guessing."""
        err = PythonSandboxValidationError(
            "Syntax error: unexpected character after line continuation "
            "character (<unknown>, line 1)"
        )
        _, suggestions = format_sandbox_error(err, 'config["k"] = \\"v\\"')
        # Hint must be present
        assert any("backslash" in s.lower() for s in suggestions)
        # ...and must come BEFORE the generic syntax suggestion
        hint_idx = next(
            i for i, s in enumerate(suggestions) if "backslash" in s.lower()
        )
        generic_idx = next(
            i
            for i, s in enumerate(suggestions)
            if "check expression syntax" in s.lower()
        )
        assert hint_idx < generic_idx

    def test_line_continuation_with_response_variable_orders_correctly(self) -> None:
        """When BOTH the variable-name prepend AND the backslash-escape hint
        fire (addon caller passes `response` and emits a backslash-escape),
        the variable-name hint must remain at index 0 — agents need the
        target-variable framing before the diagnostic."""
        err = PythonSandboxValidationError(
            "Syntax error: unexpected character after line continuation "
            "character (<unknown>, line 1)"
        )
        _, suggestions = format_sandbox_error(
            err, 'response["k"] = \\"v\\"', variable_name="response"
        )
        assert suggestions[0] == (
            "Operate on the `response` variable (in-place or reassign)"
        )
        assert "backslash" in suggestions[1].lower()
