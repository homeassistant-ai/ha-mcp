"""Which lost requests the client can prove never reached Home Assistant."""

import httpx
import pytest

from ha_mcp.client.exceptions import (
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
    HomeAssistantNotReached,
)


@pytest.mark.parametrize(
    ("cause", "never_sent"),
    [
        (httpx.ConnectError("refused"), True),
        (httpx.ConnectTimeout("connect timed out"), True),
        (httpx.PoolTimeout("no free connection"), True),
        (httpx.ProxyError("403 Forbidden"), True),
        (httpx.ReadTimeout("read timed out"), False),
        (httpx.RemoteProtocolError("server disconnected"), False),
    ],
)
def test_a_lost_request_tells_whether_it_was_sent(
    cause: httpx.TransportError, never_sent: bool
) -> None:
    lost = HomeAssistantConnectionError("lost")
    lost.__cause__ = cause

    assert lost.never_sent is never_sent


def test_a_refused_redirect_and_an_unsent_command_were_never_sent() -> None:
    assert HomeAssistantNotReached("redirect").never_sent
    assert HomeAssistantCommandNotSent("not sent").never_sent


def test_a_wrapped_refusal_counts_as_possibly_sent() -> None:
    lost = HomeAssistantConnectionError("lost")
    lost.__cause__ = HomeAssistantNotReached("redirect")

    assert not lost.never_sent
