"""The rule against typing in what the Supervisor stand-in answers
(``rules/no-typed-supervisor-replies.yml``) refuses the forms it names and
nothing else, and no test trips it."""

from pathlib import Path

import pytest

from ._rule_scan import REPO, RULES, flagged, scan

_RULE = "no-typed-supervisor-replies"


@pytest.mark.parametrize(
    ("source", "refused"),
    [
        pytest.param(
            'route.supervisor.answer("POST", PATH, {"valid": True})\n',
            True,
            id="answer",
        ),
        pytest.param(
            'core_route.supervisor.default("POST", PATH, {"valid": False})\n',
            True,
            id="default",
        ),
        pytest.param(
            'supervisor.reply("GET", PATH, payload={"result": "ok"})\n',
            True,
            id="reply-payload",
        ),
        pytest.param(
            'route.supervisor.answer("GET", PATH, [{"slug": "x"}])\n',
            True,
            id="dict-in-a-list",
        ),
        pytest.param(
            'route.supervisor.answer("POST", PATH, {})\n',
            False,
            id="api-return-ok",
        ),
        pytest.param(
            'route.supervisor.answer("POST", PATH, Model(valid=True).to_dict())\n',
            False,
            id="model",
        ),
        pytest.param(
            'route.supervisor.answer("GET", PATH, app_info(SLUG, options={"a": 1}))\n',
            False,
            id="model-built-by-a-helper",
        ),
        pytest.param(
            'core_supervisor.reply("GET", PATH, text="x", headers={"X-First-Cursor": "c"})\n',
            False,
            id="reply-headers",
        ),
        pytest.param(
            'route.client.answer("GET", PATH, {"valid": True})\n',
            False,
            id="not-the-supervisor",
        ),
    ],
)
def test_only_a_typed_supervisor_reply_is_refused(
    source: str, refused: bool, tmp_path: Path
) -> None:
    assert flagged(_RULE, source, tmp_path) is refused


def test_no_test_types_a_supervisor_reply() -> None:
    """The rule has no list of exempt files: every hit is a violation."""
    rows = scan(RULES / f"{_RULE}.yml", REPO, "tests")

    assert sorted({row["file"].replace("\\", "/") for row in rows}) == []
