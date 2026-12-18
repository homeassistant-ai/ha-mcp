"""The rule against typing a Core error code into the code that maps or
expects it (``rules/no-typed-core-codes.yml``) refuses the forms it names and
nothing else, in both test trees, and no test trips it."""

from pathlib import Path

import pytest

from ._rule_scan import REPO, RULES, flagged, scan

_CORE_CODES = "no-typed-core-codes"
_RUN = "client.run_ws_command(command, expected_error_codes="


@pytest.mark.parametrize(
    ("source", "refused"),
    [
        pytest.param('core_error_code("not_found")\n', True, id="typed-code"),
        pytest.param(
            'core_error_code((("not_found")))\n', True, id="typed-code-in-parentheses"
        ),
        pytest.param(
            'core_error_code(\n    # the code\n    "not_found",\n)\n',
            True,
            id="typed-code-after-a-comment",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code", "not_found"))\n',
            True,
            id="typed-fallback",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code") or "not_found")\n',
            True,
            id="typed-or-fallback",
        ),
        pytest.param('core_error_code("ERR_" + "X")\n', True, id="composed-code"),
        pytest.param(
            'core_error_code(reply["error_code"] if flag else "x")\n',
            True,
            id="typed-branch-of-a-condition",
        ),
        pytest.param("core_error_code(make_code())\n", True, id="code-from-a-call"),
        pytest.param(
            'core_error_code(CODES["not_found"])\n', True, id="code-as-a-maps-key"
        ),
        pytest.param(
            'core_error_code(CODES["not_" + "found"])\n',
            True,
            id="composed-code-as-a-maps-key",
        ),
        pytest.param(
            'core_error_code({"error_code": "not_found"}["error_code"])\n',
            True,
            id="read-of-a-written-dict",
        ),
        pytest.param(
            'core_error_code([{"error_code": "not_found"}][0].get("error_code"))\n',
            True,
            id="read-chained-off-written-data",
        ),
        pytest.param(
            "core_error_code((make_code  # .get\n)())\n",
            True,
            id="call-with-get-only-in-a-comment",
        ),
        pytest.param(
            'core_error_code(({"error_code": "not_found"}).get("error_code"))\n',
            True,
            id="get-of-a-written-dict",
        ),
        pytest.param(
            'core_error_code(dict(error_code="not_found").get("error_code"))\n',
            True,
            id="get-of-a-filled-in-dict",
        ),
        pytest.param(
            'core_error_code(dict([("error_code", "not_found")]).get("error_code"))\n',
            True,
            id="get-of-a-dict-of-written-pairs",
        ),
        pytest.param(
            'core_error_code((reply or {"error_code": "not_found"}).get("error_code"))\n',
            True,
            id="get-of-a-reply-or-written-data",
        ),
        pytest.param(
            "core_error_code(\n"
            '    (reply if flag else {"error_code": "not_found"}).get("error_code")\n'
            ")\n",
            True,
            id="get-of-written-data-under-a-condition",
        ),
        pytest.param('core_error_code("not_found"[:])\n', True, id="slice-of-a-code"),
        pytest.param(
            'core_error_code(CODES["not_" "found"])\n',
            True,
            id="split-code-as-a-maps-key",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code", CODES["not_found"]))\n',
            True,
            id="fallback-keyed-by-a-code",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code", (CODES["not_found"])))\n',
            True,
            id="fallback-keyed-by-a-code-in-parentheses",
        ),
        pytest.param(
            "core_error_code(\n"
            '    reply.get("error_code", reply.get("code", (reply.get("error", "not_found"))))\n'
            ")\n",
            True,
            id="typed-fallback-of-a-fallback",
        ),
        pytest.param(
            'core_error_code((CODES.get("not_found")))\n',
            True,
            id="code-as-a-maps-get-key",
        ),
        pytest.param(
            'core_error_code((reply.get("error_code", "not_found")))\n',
            True,
            id="typed-fallback-in-parentheses",
        ),
        pytest.param(
            'core_error_code((reply.get)("error_code", "not_found"))\n',
            True,
            id="typed-fallback-of-a-read-in-parentheses",
        ),
        pytest.param(
            '( core_error_code )("not_found")\n', True, id="helper-in-parentheses"
        ),
        pytest.param(
            '((responses).core_error_code)("not_found")\n',
            True,
            id="helper-of-a-module-in-parentheses",
        ),
        pytest.param(
            'responses . core_error_code("not_found")\n',
            True,
            id="helper-of-a-module-with-spaces",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code", FALLBACK))\n',
            True,
            id="fallback-from-a-name",
        ),
        pytest.param(
            '@pytest.mark.parametrize("code", ["not_found"])\n'
            "def test_x(code):\n    assert core_error_code(code) is expected\n",
            True,
            id="row-through-a-name",
        ),
        pytest.param("responses.core_error_code(code)\n", True, id="module-attribute"),
        pytest.param('core_error_code(code="not_found")\n', True, id="code-keyword"),
        pytest.param(
            'core_error_code(refused.value.code, translation_key="service_not_found")\n',
            True,
            id="typed-translation-key",
        ),
        pytest.param(
            'core_error_code(refused.value.code, translation_domain="homeassistant")\n',
            True,
            id="typed-translation-domain",
        ),
        pytest.param(
            "core_error_code(refused.value.code, **kwargs)\n", True, id="keyword-splat"
        ),
        pytest.param("core_error_code(*row)\n", True, id="row-splat"),
        pytest.param('ha_error_code_field("not_found")\n', True, id="typed-field"),
        pytest.param("ha_error_code_field(code)\n", True, id="field-from-a-name"),
        pytest.param(
            'ha_error_code_field(code="not_found")\n', True, id="field-keyword"
        ),
        pytest.param("ha_error_code_field(*row)\n", True, id="field-splat"),
        pytest.param(
            f'{_RUN}frozenset({{"not_found"}}))\n', True, id="typed-expected-codes"
        ),
        pytest.param(f"{_RUN}CODES)\n", True, id="expected-codes-from-a-name"),
        pytest.param(
            f"{_RUN}frozenset(CODES))\n", True, id="expected-codes-built-from-a-name"
        ),
        pytest.param(
            f'{_RUN}frozenset({{reply.get("error_code", "not_found")}}))\n',
            True,
            id="expected-codes-fallback",
        ),
        pytest.param(
            f'{_RUN}frozenset({{CODES["not_found"]}}))\n',
            True,
            id="expected-codes-keyed-by-a-code",
        ),
        pytest.param(
            f'{_RUN}frozenset({{CODES.get("not_found")}}))\n',
            True,
            id="expected-codes-got-by-a-code",
        ),
        pytest.param(
            f'{_RUN}frozenset({{(str.lower)("not_found")}}))\n',
            True,
            id="expected-codes-from-a-method-in-parentheses",
        ),
        pytest.param(
            f'spy.assert_called_once_with(\n    {_RUN}frozenset({{"not_found"}}))\n)\n',
            True,
            id="command-inside-a-spy-assertion",
        ),
        pytest.param(
            'client.call(command, expected_error_codes=frozenset({"not_found"}))\n',
            True,
            id="clients-own-call",
        ),
        pytest.param(
            "(client.run_ws_command  # .assert_fake\n"
            ')(command, expected_error_codes={"not_found"})\n',
            True,
            id="command-with-assert-only-in-a-comment",
        ),
        pytest.param(
            "make_client(mock).call(\n"
            '    command, expected_error_codes=frozenset({"not_found"})\n'
            ")\n",
            True,
            id="call-on-a-client-made-from-mock",
        ),
        pytest.param(
            'HomeAssistantCommandError("Command failed", "not_found")\n',
            True,
            id="typed-refusal",
        ),
        pytest.param(
            'HomeAssistantCommandError("Command failed", code="not_found")\n',
            True,
            id="typed-refusal-keyword",
        ),
        pytest.param(
            "HomeAssistantCommandError(\n"
            '    str(refused.value), refused.value.code, translation_key="service_not_found"\n'
            ")\n",
            True,
            id="typed-refusal-translation-key",
        ),
        pytest.param(
            "HomeAssistantCommandError(\n"
            '    str(refused.value), refused.value.code, translation_domain="homeassistant"\n'
            ")\n",
            True,
            id="typed-refusal-translation-domain",
        ),
        pytest.param(
            'HomeAssistantCommandError("Command failed", **kwargs)\n',
            True,
            id="refusal-splat",
        ),
        pytest.param(
            'ws_failure_code({"error_code": "not_found"})\n', True, id="typed-reply"
        ),
        pytest.param(
            'raise_core_refusal("x", {"error_code": "not_found"})\n',
            True,
            id="typed-reply-raised",
        ),
        pytest.param(
            'ws_failure_code(result={"error_code": "not_found"})\n',
            True,
            id="typed-reply-keyword",
        ),
        pytest.param(
            'raise_core_refusal("x", result={"error_code": "not_found"})\n',
            True,
            id="typed-reply-raised-keyword",
        ),
        pytest.param(
            'ws_failure_code((({"error_code": "not_found"})))\n',
            True,
            id="typed-reply-in-parentheses",
        ),
        pytest.param("ws_failure_code(*args)\n", True, id="reply-splat"),
        pytest.param(
            'ws_failure_code({**{"error_code": "not_found"}})\n',
            True,
            id="typed-reply-unpacked",
        ),
        pytest.param(
            'raise_core_refusal("x", result=reply | {"error_code": "not_found"})\n',
            True,
            id="typed-reply-merged",
        ),
        pytest.param(
            'ws_failure_code(dict(error_code="not_found"))\n',
            True,
            id="typed-reply-from-dict",
        ),
        pytest.param(
            'ws_failure_code(dict({"error_code": "not_found"}))\n',
            True,
            id="typed-reply-from-dict-of-a-mapping",
        ),
        pytest.param(
            'ws_failure_code(dict(**{"error_code": "not_found"}))\n',
            True,
            id="typed-reply-from-dict-of-an-unpack",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    dict({"error_code": reply["error_code"]}, error_code="not_found")\n'
            ")\n",
            True,
            id="typed-keyword-over-a-mapping",
        ),
        pytest.param(
            "dict(\n"
            '    error_code=reply["error_code"],\n'
            '    mapped=ws_failure_code({"error_code": "not_found"}),\n'
            ")\n",
            True,
            id="typed-reply-inside-another-dict-call",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    {"error_code": reply["error_code"]} | {"error_code": "not_found"}\n'
            ")\n",
            True,
            id="typed-field-on-the-right-of-a-merge",
        ),
        pytest.param(
            'ws_failure_code({KEY: "not_found"})\n', True, id="typed-reply-under-a-name"
        ),
        pytest.param(
            'ws_failure_code({"""error_code""": "not_found"})\n',
            True,
            id="typed-reply-under-a-triple-quoted-key",
        ),
        pytest.param(
            'ws_failure_code({"error_" "" r"code": "not_found"})\n',
            True,
            id="typed-reply-under-a-split-key",
        ),
        pytest.param(
            'ws_failure_code({( "error_code" ): "not_found"})\n',
            True,
            id="typed-reply-key-in-parentheses",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    {"error_code": reply["error_code"], "translation_key": "service_not_found"}\n'
            ")\n",
            True,
            id="typed-reply-translation-key",
        ),
        pytest.param("core_error_code(refused.value.code)\n", False, id="cores-answer"),
        pytest.param(
            "core_error_code((refused.value.code))\n",
            False,
            id="cores-answer-in-parentheses",
        ),
        pytest.param(
            'core_error_code(reply["error_code"], entity_id="light.x")\n',
            False,
            id="reply-key",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code"))\n', False, id="reply-get"
        ),
        pytest.param(
            'core_error_code(reply["error"]["code"])\n', False, id="nested-reply-key"
        ),
        pytest.param(
            'core_error_code(reply["""error_code"""])\n',
            False,
            id="triple-quoted-reply-key",
        ),
        pytest.param(
            'core_error_code(reply["" "error_" "" r"code" ""])\n',
            False,
            id="split-reply-key",
        ),
        pytest.param(
            "spy.assert_has_calls(\n"
            "    [\n"
            "        mock.  # the expectation\n"
            '        call(command, expected_error_codes=frozenset({"not_found"}))\n'
            "    ]\n"
            ")\n",
            False,
            id="expected-value-of-mocks-call-after-a-comment",
        ),
        pytest.param(f'{_RUN}frozenset({{""}}))\n', False, id="empty-expected-code"),
        pytest.param(
            "spy.assert_has_calls(\n"
            '    [call(command, expected_error_codes=frozenset({"not_found"}))]\n'
            ")\n",
            False,
            id="expected-value-of-a-spys-call",
        ),
        pytest.param(
            "spy.assert_has_calls(\n"
            "    [\n"
            "        (\n"
            "            (unittest).mock  # the expected call\n"
            "        ).call(\n"
            '            command, expected_error_codes=frozenset({"not_found"})\n'
            "        )\n"
            "    ]\n"
            ")\n",
            False,
            id="expected-value-of-mocks-call-in-parentheses",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code", reply.get("code")))\n',
            False,
            id="fallback-to-another-read",
        ),
        pytest.param(
            "core_error_code(\n"
            "    reply.get(\n"
            '        "error_code",\n'
            '        replies[settings.get("which", "primary")]["error_code"],\n'
            "    )\n"
            ")\n",
            False,
            id="fallback-to-a-reply-picked-with-a-default",
        ),
        pytest.param(
            f"{_RUN}frozenset(\n"
            '    {reply.get("error_code", replies[settings.get("which", "primary")]["error_code"])}\n'
            "))\n",
            False,
            id="expected-code-from-a-reply-picked-with-a-default",
        ),
        pytest.param(
            'core_error_code(reply.get("error_code") or None)\n',
            False,
            id="read-or-no-code",
        ),
        pytest.param(
            'core_error_code(reply["error_code"] if reply else None)\n',
            False,
            id="read-under-a-condition",
        ),
        pytest.param(
            'core_error_code(getattr(refused.value, "code", None))\n',
            False,
            id="getattr-read",
        ),
        pytest.param(
            "core_error_code(\n"
            "    refused.value.code,\n"
            "    translation_domain=refused.value.translation_domain,\n"
            "    translation_key=refused.value.translation_key,\n"
            ")\n",
            False,
            id="cores-translation",
        ),
        pytest.param("core_error_code(None)\n", False, id="no-code"),
        pytest.param(
            'core_error_code(reply.get("error_code", None))\n',
            False,
            id="fallback-to-no-code",
        ),
        pytest.param('ha_error_code_field("")\n', False, id="empty-code"),
        pytest.param('ha_error_code_field("" "")\n', False, id="split-empty-code"),
        pytest.param(
            f"{_RUN}frozenset({{ERR_NOT_FOUND}}))\n", False, id="cores-constant"
        ),
        pytest.param(
            f"{_RUN}frozenset({{(ERR_NOT_FOUND)}}))\n",
            False,
            id="cores-constant-in-parentheses",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    {"success": False, "err" "or": "Command failed", "error_code": reply["error_code"]}\n'
            ")\n",
            False,
            id="reply-with-cores-code-and-other-fields",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    {**{"error_code": "not_found"}, "error_code": reply["error_code"]}\n'
            ")\n",
            False,
            id="typed-field-a-later-key-replaces",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    dict({**{"error_code": "not_found"}}, error_code=reply["error_code"])\n'
            ")\n",
            False,
            id="typed-field-a-keyword-replaces",
        ),
        pytest.param(
            "ws_failure_code(\n"
            '    {"error_code": "not_found"} | extra | {"error_code": reply["error_code"]}\n'
            ")\n",
            False,
            id="typed-field-a-later-merge-replaces",
        ),
        pytest.param(
            'core_error_code(dict(reply).get("error_code"))\n',
            False,
            id="get-of-a-copied-reply",
        ),
        pytest.param(
            'core_error_code(dict(**reply).get("error_code"))\n',
            False,
            id="get-of-an-unpacked-reply",
        ),
        pytest.param(
            'core_error_code(reply . get("error_code"))\n',
            False,
            id="reply-get-with-spaces",
        ),
        pytest.param(
            'raise_core_refusal("x", reply, context | {"error_code": "not_found"})\n',
            False,
            id="context-dict-merged",
        ),
        pytest.param(
            f'{_RUN}frozenset({{reply["error_code"]}}))\n',
            False,
            id="expected-codes-from-a-reply-key",
        ),
        pytest.param(
            f'{_RUN}frozenset({{reply.get("error_code")}}))\n',
            False,
            id="expected-codes-from-a-reply-get",
        ),
        pytest.param(
            f"{_RUN}frozenset(\n"
            '    {reply.get(("error_code")), reply[("error_code")], (reply.get)("error_code")}\n'
            "))\n",
            False,
            id="expected-codes-reply-key-in-parentheses",
        ),
        pytest.param(
            "send.assert_awaited_once_with(\n"
            '    command, expected_error_codes=frozenset({"not_found"})\n'
            ")\n",
            False,
            id="expected-value-of-a-spy",
        ),
        pytest.param(
            'assert core_error_code(refused.value.code).value == "not_found"\n',
            False,
            id="expected-value",
        ),
        pytest.param(
            'HomeAssistantCommandError("Command failed: no answer")\n',
            False,
            id="refusal-without-a-code",
        ),
        pytest.param(
            "HomeAssistantCommandError(\n"
            "    # no code\n"
            '    "Command failed: no answer",\n'
            ")\n",
            False,
            id="refusal-without-a-code-after-a-comment",
        ),
        pytest.param(
            "HomeAssistantCommandError(\n"
            "    str(refused.value),\n"
            "    refused.value.code,\n"
            "    translation_key=refused.value.translation_key,\n"
            ")\n",
            False,
            id="refusal-with-cores-code",
        ),
        pytest.param("ws_failure_code(reply)\n", False, id="cores-reply"),
        pytest.param(
            'raise_core_refusal("x", result=reply)\n', False, id="cores-reply-keyword"
        ),
        pytest.param(
            'ha_error_code_field((""))\n', False, id="empty-code-in-parentheses"
        ),
        pytest.param(
            'raise_core_refusal("x", reply, context={"error_code": "not_found"})\n',
            False,
            id="another-arguments-dict",
        ),
        pytest.param(
            'raise_core_refusal("x", reply, {"error_code": "not_found"})\n',
            False,
            id="context-dict-by-position",
        ),
        pytest.param(
            'raise_core_refusal("x", reply, ({"error_code": "not_found"}))\n',
            False,
            id="context-dict-in-parentheses",
        ),
        pytest.param(
            'assert result == {"success": False, "error_code": "not_found"}\n',
            False,
            id="expected-reply",
        ),
        pytest.param(
            'other(*row, code="not_found")\n', False, id="another-functions-code"
        ),
    ],
)
def test_only_a_typed_core_code_is_refused(
    source: str, refused: bool, tmp_path: Path
) -> None:
    assert flagged(_CORE_CODES, source, tmp_path) is refused


def test_a_typed_core_code_is_refused_in_the_app_tests_too(tmp_path: Path) -> None:
    sample = tmp_path / "tests" / "addon" / "test_sample.py"
    sample.parent.mkdir(parents=True)
    sample.write_text('core_error_code("not_found")\n', encoding="utf-8")

    rows = scan(RULES / f"{_CORE_CODES}.yml", tmp_path, "tests/addon/test_sample.py")

    assert [row["ruleId"] for row in rows] == [_CORE_CODES]


def test_no_test_types_a_core_code() -> None:
    """The rule has no list of exempt files: every hit is a violation."""
    rows = scan(RULES / f"{_CORE_CODES}.yml", REPO, "tests")

    assert sorted({row["file"].replace("\\", "/") for row in rows}) == []
