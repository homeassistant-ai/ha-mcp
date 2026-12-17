"""The dev environment's OpenThread Border Router emulator, over its REST API.

``.github/dev-ha-env/emulators/otbr_fake/otbr_fake.py`` is served on a loopback
port and sent the requests a client of ot-br-posix's REST API sends. A test
asserts on the answer and on the dataset the emulator then serves, against
what ot-br-posix and OpenThread do with the same request.
"""

from __future__ import annotations

import importlib.util
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SOURCE = (
    Path(__file__).resolve().parents[4]
    / ".github"
    / "dev-ha-env"
    / "emulators"
    / "otbr_fake"
    / "otbr_fake.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("otbr_fake", _SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Router:
    """The emulator on a loopback port, and a client for it."""

    def __init__(self, with_dataset: bool) -> None:
        self.module = _load()
        self.module.Handler.state = self.module.State(with_dataset)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.module.Handler)
        # server_close() waits only for request threads that are not daemons;
        # a daemon one still finishing outlived the test.
        self.server.daemon_threads = False
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(
        self,
        method: str,
        path: str,
        body: str | None = None,
        ctype: str = "application/json",
    ) -> tuple[int | None, Any]:
        """The status and parsed body; no status when the connection gave no answer."""
        request = urllib.request.Request(
            self.base + path, method=method, data=body.encode() if body else None
        )
        if body is not None:
            request.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                raw = response.read().decode()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode() or "null")
        except urllib.error.URLError, ConnectionError:
            return None, None

    def active(self) -> Any:
        return self.call("GET", "/node/dataset/active")

    def close(self) -> None:
        self.module.Handler.state.cancel_pending()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@pytest.fixture
def router(socket_enabled: None) -> Iterator[Router]:
    """A router with no dataset and Thread disabled, as the app starts."""
    started = Router(with_dataset=False)
    yield started
    started.close()


@pytest.fixture
def leader(socket_enabled: None) -> Iterator[Router]:
    """A router started with its fixed dataset, Thread enabled: the leader."""
    started = Router(with_dataset=True)
    assert started.call("PUT", "/node/state", json.dumps("enable"))[0] == 200
    yield started
    started.close()


def test_a_dataset_with_a_repeated_tlv_is_refused(router: Router) -> None:
    """OpenThread refuses a dataset that carries the same TLV type twice."""
    two_channels = "000300000B" + "000300000F"

    status, _ = router.call("PUT", "/node/dataset/active", two_channels, "text/plain")

    assert status == 500
    assert router.active()[0] == 204


@pytest.mark.parametrize(
    ("path", "body", "refused_with"),
    [
        ("/node/dataset/active", {"panId": 0xFFFF}, 500),
        (
            "/node/dataset/pending",
            {
                "activeDataset": {"activeTimestamp": {"seconds": 9}, "panId": 0xFFFF},
                "delay": 30000,
            },
            409,
        ),
    ],
)
def test_a_dataset_openthread_would_not_store_is_refused(
    leader: Router, path: str, body: dict[str, Any], refused_with: int
) -> None:
    """The broadcast PAN ID names no network; OpenThread stores no dataset with it."""
    if path.endswith("active"):
        leader.call("PUT", "/node/state", json.dumps("disable"))
    before = leader.active()[1]

    status, _ = leader.call("PUT", path, json.dumps(body))

    assert status == refused_with
    assert leader.active()[1] == before
    assert leader.call("GET", "/node/dataset/pending")[0] == 204


def test_a_null_field_leaves_the_stored_value(leader: Router) -> None:
    """ot-br-posix reads a JSON null as a field left out, not as a removal."""
    leader.call("PUT", "/node/state", json.dumps("disable"))
    stored = leader.active()[1]["activeTimestamp"]

    status, _ = leader.call(
        "PUT", "/node/dataset/active", json.dumps({"activeTimestamp": None})
    )

    assert status == 200
    assert leader.active()[1]["activeTimestamp"] == stored


_HUGE = "1" + "0" * 400  # a JSON integer no float can hold


@pytest.mark.parametrize(
    ("path", "body", "answered_with"),
    [
        ("/node/dataset/active", '{"activeTimestamp": {"seconds": 1e400}}', 400),
        ("/node/dataset/active", '{"panId": ' + _HUGE + "}", 200),
        (
            "/node/dataset/pending",
            '{"activeDataset": {}, "pendingTimestamp": {"seconds": 1e400}, "delay": 30000}',
            400,
        ),
        ("/node/dataset/pending", '{"activeDataset": {}, "delay": 1e400}', 400),
    ],
)
def test_a_number_too_large_for_a_float_gets_an_answer(
    leader: Router, path: str, body: str, answered_with: int
) -> None:
    """Such a number must not drop the connection: an integer still converts."""
    if path.endswith("active"):
        leader.call("PUT", "/node/state", json.dumps("disable"))

    status, _ = leader.call("PUT", path, body)

    assert status == answered_with
