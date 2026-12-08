"""Guards for the vendored uvicorn copy the in-process server runs on (#3335).

Inside Home Assistant the shared ``uvicorn`` is imported by Core's own code
(``import mcp`` loads it) before ha-mcp's install can upgrade it on disk. A
server built on that shared copy pairs the cached ``uvicorn.config`` with the
protocol modules ``Config.load()`` imports fresh from the newer files, and
every connection is then accepted and closed without a response or a log line.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_VENDORED_TREE = _REPO_ROOT / "src" / "ha_mcp" / "_vendor" / "uvicorn"
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import vendor_fastmcp  # noqa: E402
import vendor_uvicorn  # noqa: E402

# Home Assistant's shared uvicorn as #3335 left it: the modules ``import mcp``
# loaded stay cached, and anything else would come from newer files on disk.
# Building the cached Config or Server, or loading another shared module (as
# Config.load() does for its protocol classes), fails. The listener is
# configured as embedded_server.py configures it.
_LISTENER_PROBE = """
import asyncio, importlib.abc, socket, sys

import uvicorn
import ha_mcp

class StaleSharedUvicorn(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] == "uvicorn" and fullname not in sys.modules:
            raise ImportError(f"shared {fullname} loaded from newer files")
        return None

def stale(*args, **kwargs):
    raise RuntimeError("the cached shared uvicorn was used")

sys.meta_path.insert(0, StaleSharedUvicorn())
uvicorn.Config.__init__ = stale
uvicorn.Server.__init__ = stale

from ha_mcp.embedded_uvicorn import Config, Server

async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-length", b"2")]})
    await send({"type": "http.response.body", "body": b"ok"})

async def main():
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = Server(Config(app, lifespan="on", ws="none", log_config=None,
                           access_log=False))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n")
    reply = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    server.should_exit = True
    await task
    print(reply.split(b"\\r\\n", 1)[0].decode() if reply else "EOF, zero bytes")

asyncio.run(main())
"""


def test_in_process_listener_answers_while_home_assistant_holds_a_stale_uvicorn():
    """The server must not depend on the uvicorn Home Assistant already imported."""
    completed = subprocess.run(
        [sys.executable, "-c", _LISTENER_PROBE],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-3000:]
    assert completed.stdout.strip().splitlines()[-1] == "HTTP/1.1 200 OK"


def _imports_shared_uvicorn(path: Path) -> bool:
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.Import) and any(
            a.name.split(".")[0] == "uvicorn" for a in node.names
        ):
            return True
        if (
            isinstance(node, ast.ImportFrom)
            and not node.level
            and (node.module or "").split(".")[0] == "uvicorn"
        ):
            return True
    return False


def test_nothing_the_in_process_server_loads_imports_the_shared_uvicorn():
    """A shared-uvicorn import on the component's path brings #3335 back."""
    component = _REPO_ROOT / "custom_components" / "ha_mcp_tools"
    in_process_modules = [
        *component.rglob("*.py"),
        # The direct listener's guard wraps the app the vendored server runs.
        _REPO_ROOT / "src" / "ha_mcp" / "ipv6_lan_guard.py",
    ]
    offenders = [
        str(path.relative_to(_REPO_ROOT))
        for path in in_process_modules
        if _imports_shared_uvicorn(path)
    ]
    assert not offenders, f"use ha_mcp.embedded_uvicorn instead: {offenders}"


def test_vendored_uvicorn_is_the_pinned_release():
    """A pin bump that skips scripts/vendor_uvicorn.py must not ship the old copy."""
    from ha_mcp._vendor import uvicorn

    pin = vendor_uvicorn.read_pin()
    assert uvicorn.__version__ == pin
    marker = (_VENDORED_TREE / "VENDORED").read_text("utf-8").splitlines()[0]
    assert marker == f"uvicorn=={pin}"


def test_vendored_uvicorn_is_unedited():
    """A hand edit or a truncated sync must not pass for the pinned release."""
    manifest = _VENDORED_TREE / vendor_fastmcp.MANIFEST_NAME
    recorded = manifest.read_text("utf-8").splitlines()
    assert vendor_fastmcp.manifest_lines(_VENDORED_TREE) == recorded
