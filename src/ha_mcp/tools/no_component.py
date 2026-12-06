"""Code that serves only installs without the ``ha_mcp_tools`` component.

The embedded server runs inside the component, so it never takes such a path:
where the component does not answer there, the tool fails instead.
"""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Callable
from typing import Any, NoReturn

from ..config import is_embedded_mode
from ..errors import ErrorCode, create_error_response
from .helpers import raise_tool_error

logger = logging.getLogger(__name__)


def refuse_in_embedded(what: str, reason: str) -> NoReturn:
    """Raise the embedded server's error for ``what``, which could not run."""
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_COMMAND_FAILED,
            f"{what} failed in the embedded server: {reason}",
            context={"component_path": what},
        )
    )


def _enter(name: str) -> None:
    """Raise in the embedded server; elsewhere log ``name`` at DEBUG on this
    module's logger, which the unit tests watch."""
    if is_embedded_mode():
        refuse_in_embedded(name, "it serves installs without the component")
    logger.debug("No-component path %s", name)


def taking_no_component_path(name: str) -> None:
    """The caller is about to take a no-component path it does not mark with
    ``no_component_only``: raises in the embedded server like one."""
    _enter(name)


def no_component_only[F: Callable[..., Any]](func: F) -> F:
    """Mark ``func`` as a path for installs without the component: it raises
    in the embedded server."""
    name = f"{func.__module__}.{func.__qualname__}"

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            _enter(name)
            return await func(*args, **kwargs)

        return async_wrapper  # type: ignore[return-value]

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _enter(name)
        return func(*args, **kwargs)

    return wrapper  # type: ignore[return-value]
