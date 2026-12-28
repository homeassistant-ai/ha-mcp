"""Name the real import error behind an embedded-server start failure (issue #2239).

The server's own dependencies are private to the bundle. What it shares with
Core is Core's own runtime: the packages Core pins exactly, the boundaries
``scripts/bundle_component.py`` lists, and what those load from Core's
site-packages (idna, under httpx). When an import still fails inside the
server, the outermost message can be a library's fallback hint ("FastMCP server
support is not installed") that names the one thing that is not wrong, so the
repair shows the deepest ``ImportError`` instead.
"""

from __future__ import annotations


def root_import_failure(exc: BaseException) -> BaseException:
    """Return the deepest :class:`ImportError` in ``exc``'s chain.

    ``__cause__`` wins over ``__context__``, and ``__context__`` is followed
    only when it was not suppressed by ``raise ... from None``. ``exc`` is
    returned unchanged when the chain holds no ``ImportError``. A cycle in the
    chain terminates rather than hangs.
    """
    deepest: BaseException | None = None
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ImportError):
            deepest = current
        following = current.__cause__
        if following is None and not current.__suppress_context__:
            following = current.__context__
        current = following
    return deepest if deepest is not None else exc


def describe_dependency_failure(exc: BaseException) -> str:
    """Say which import failed and what clears it.

    On the official images every package the server shares with Core is part
    of Core's install, so updating the image cannot help: a package moved on
    disk under the running Core clears on restart, and an installation outside
    the official images supplies HA-MCP's dependencies itself.
    """
    message = str(exc).strip()
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return (
        f"The underlying failure is: {text}. Restart Home Assistant. If it still "
        "fails, report the issue; a Home Assistant installed outside the official "
        "images must provide this package itself."
    )
