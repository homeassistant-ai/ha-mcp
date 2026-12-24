"""``ha_mcp_tools/logbook_events`` — Core's own logbook processor, in-process.

``ha_get_logs(source='logbook')`` runs Core's logbook query in the live Home
Assistant process through this command, so row shape, entity names and the
context-derived fields come from Core's ``EventProcessor`` itself (the exact
flags the REST ``/api/logbook`` view uses: ``timestamp=False`` for ISO ``when``
values and ``include_entity_name=True``) instead of a server-side
reimplementation of Core's naming rules.

Filters are the superset Core's ``logbook/get_events`` WebSocket command takes —
``entity_ids``, ``device_ids`` and ``context_id`` (the latter cannot be combined
with the other two; Core's ``EventProcessor`` asserts on it). ``action_calls``
reads Core's ``logbook/get_action_calls`` view instead, for a time window only
and without entity names. ``page`` asks for one bounded recorder page
(``logbook_page``). Validation and the
event-type/entity filters run on the loop; the recorder query AND the result
encoding run in the executor (Core's own ``_ws_formatted_get_events`` approach),
and the finished message goes out through :class:`seam.PreSerializedResult` so
a large window cannot stall the event loop during serialization.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import voluptuous as vol
from homeassistant.components.logbook.helpers import (
    async_determine_event_types,
    async_filter_entities,
)
from homeassistant.components.logbook.processor import EventProcessor
from homeassistant.components.recorder import get_instance
from homeassistant.components.websocket_api import messages
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.json import json_bytes
from homeassistant.loader import IntegrationNotLoaded
from homeassistant.util import dt as dt_util

from ..component_command import ComponentCommand
from .logbook_page import read_logbook_page
from .seam import PreSerializedResult


def _empty_result(msg_id: int, page: dict[str, Any] | None) -> bytes:
    """The pre-serialized empty result message (tiny; safe on the loop)."""
    payload: bytes = json_bytes(
        messages.result_message(
            msg_id,
            []
            if page is None
            else {
                "entries": [],
                "total": 0,
                "skip": page["skip"],
                "matched": 0,
                "after": None,
            },
        )
    )
    return payload


def _serialize_logbook_result(
    msg_id: int,
    start_time: datetime,
    end_time: datetime,
    event_processor: EventProcessor,
    page: dict[str, Any] | None,
) -> bytes:
    """Fetch the rows and encode the result message in the executor.

    Mirrors Core's own ``_ws_formatted_get_events``: the recorder query and the
    JSON encoding both run off the event loop, so a large window cannot stall
    Home Assistant while its response is built.
    """
    result = (
        read_logbook_page(event_processor, start_time, end_time, page)
        if page is not None
        else event_processor.get_events(start_time, end_time)
    )
    payload: bytes = json_bytes(messages.result_message(msg_id, result))
    return payload


async def _logbook_events(
    hass: HomeAssistant, msg: dict[str, Any]
) -> PreSerializedResult:
    """Validate the request and run Core's query + encoding in the executor."""
    start_time = dt_util.as_utc(msg["start_time"])
    end_time = dt_util.as_utc(msg.get("end_time") or dt_util.utcnow())

    entity_ids = msg.get("entity_ids")
    device_ids = msg.get("device_ids")
    context_id = msg.get("context_id")
    page = msg.get("page")
    action_calls = msg.get("action_calls", False)

    # Core's processor refuses ids beside either of these, so it gets them whole.
    if entity_ids and not (action_calls or context_id):
        entity_ids = async_filter_entities(hass, entity_ids)
        if not entity_ids and not device_ids:
            # Everything has been filtered away
            return PreSerializedResult(payload=_empty_result(msg["id"], page))

    if start_time > dt_util.utcnow():
        return PreSerializedResult(payload=_empty_result(msg["id"], page))

    if "logbook" not in hass.data:
        # Core's processor reads its config from ``hass.data[DOMAIN]``; without
        # the integration loaded the query cannot run (the REST/WS views are
        # registered by logbook too).
        raise HomeAssistantError(str(IntegrationNotLoaded("logbook")))

    event_types = (
        (EVENT_CALL_SERVICE,)
        if action_calls
        else async_determine_event_types(hass, entity_ids, device_ids)
    )
    try:
        event_processor = EventProcessor(
            hass,
            event_types,
            entity_ids,
            device_ids,
            context_id,
            timestamp=False,
            include_entity_name=not action_calls,
            action_calls=action_calls,
        )
    except AssertionError as err:  # Core's refusal of a combination of filters
        raise HomeAssistantError(str(err)) from err
    payload = await get_instance(hass).async_add_executor_job(
        _serialize_logbook_result,
        msg["id"],
        start_time,
        end_time,
        event_processor,
        page,
    )
    return PreSerializedResult(payload=payload)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="logbook_events",
        schema={
            vol.Optional("action_calls"): bool,
            vol.Required("start_time"): cv.datetime,
            vol.Optional("end_time"): cv.datetime,
            vol.Optional("entity_ids"): [cv.entity_id],
            vol.Optional("device_ids"): [str],
            vol.Optional("context_id"): str,
            vol.Optional("page"): {
                vol.Required("order"): vol.In(("oldest", "newest")),
                vol.Required("limit"): vol.All(int, vol.Range(min=1, max=500)),
                vol.Required("skip"): vol.All(int, vol.Range(min=0)),
                vol.Optional("search"): str,
                vol.Optional("count_only"): bool,
                vol.Optional("after"): vol.ExactSequence(
                    [vol.Coerce(float), vol.In((0, 1)), int]
                ),
                vol.Optional("used_bytes"): vol.All(int, vol.Range(min=0)),
            },
        },
        handler=_logbook_events,
    ),
)
