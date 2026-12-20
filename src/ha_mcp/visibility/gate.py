"""Whether the component's visibility filter applies, from the operator's config."""

from __future__ import annotations

import asyncio
import logging

from . import resolver
from .model import VisibilityWire

logger = logging.getLogger(__name__)


async def component_visibility_state() -> tuple[bool, VisibilityWire | None, bool]:
    """Load the visibility config once and report ``(active, wire, enforce)``
    for a call the component serves.

    Active is :attr:`VisibilityConfig.may_hide`: the component judges the
    dimensions itself. A load error reports ``(True, None, True)``: there is
    no config to send, and the caller says so.
    """
    try:
        config = await asyncio.to_thread(
            resolver.load_visibility_config, resolver.get_data_dir()
        )
    except Exception:
        logger.warning(
            "entity visibility config load failed; filter disabled", exc_info=True
        )
        return True, None, True
    active = config.may_hide
    return active, config.to_wire(), active and config.enforce
