"""The native-contract check's ``discarded-reply`` rule: a call on the client
whose answer is thrown away is reported."""

from __future__ import annotations

from pathlib import Path

import pytest

from ._native_contract_repo import TOOL
from ._native_contract_repo import base as _base
from ._native_contract_repo import check as _check
from ._native_contract_repo import repo as repo
from ._native_contract_repo import write as _write


@pytest.mark.parametrize(
    "source",
    [
        "async def f(client):\n    await client.run_ws_command({'type': 'x'})\n",
        (
            "class T:\n    async def f(self):\n"
            "        await self._client.call_service('light', 'turn_on')\n"
        ),
        "async def f(ws_client):\n    await ws_client.send_command('x')\n",
    ],
    ids=["client", "the-tools-client", "websocket-client"],
)
def test_an_answer_thrown_away_is_reported(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """The tool then reports its own account of a write, as the category it
    sent in place of the registry entry Home Assistant returned."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: source})

    assert "new discarded-reply " in _check(repo, base, capsys)


@pytest.mark.parametrize(
    "source",
    [
        (
            "async def f(client):\n"
            "    entry = await client.run_ws_command({'type': 'x'})\n"
            "    return entry\n"
        ),
        "async def f(client):\n    return await client.run_ws_command({'type': 'x'})\n",
        "async def f(ws_client, sub):\n    await ws_client.release_subscription(sub)\n",
        "async def f(client):\n    await manager_for(client).snapshot()\n",
        "async def f(store):\n    await store.save()\n",
    ],
    ids=["kept", "returned", "released", "a-helpers-method", "no-client"],
)
def test_a_kept_answer_and_a_call_without_one_pass(
    repo: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """Every release of a subscription would otherwise need an exception."""
    base = _base(repo, {TOOL: "X = 1\n"})
    _write(repo, {TOOL: source})

    assert _check(repo, base, capsys) == ""
