"""WebSocket-event-driven wait helpers for config writes and service calls.

Each helper confirms that an operation reached the entity registry or state
machine before the calling tool returns (#1152): it subscribes to Core's events,
then samples over REST, and samples again on each event for its entity. The
subscription is live before the first sample: the sample shows a change that
came earlier, an event one that comes later. Without a working WebSocket the
wait raises ``HomeAssistantConnectionError``, and for a rejected token
``HomeAssistantAuthError``; the write it follows has landed, so callers report
either as a warning.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ..client.exceptions import NO_ANSWER_ERRORS
from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from .frontend_text import frontend_text_after_write
from .helpers import read_or_warn

logger = logging.getLogger(__name__)

POLLING_BACKSTOP_INTERVAL = 2.0
"""Seconds between REST samples while no event arrives, so a subscription that
delivers nothing still resolves within the helper's timeout."""


async def _get_waiter_ws_client(client: Any) -> Any:
    """The client's connected WebSocket, for a waiter's subscriptions."""
    # Import cycle: websocket_client → rest_client → ws_waiters.
    from ..client.websocket_client import get_websocket_client

    return await get_websocket_client(
        url=client.base_url,
        token=client.token,
        verify_ssl=getattr(client, "verify_ssl", None),
    )


async def _ws_subscribe_all(
    ws_client: Any,
    event_types: tuple[str, ...],
    handler: Any,
    attached_handlers: list[str],
    sub_ids: list[int],
) -> None:
    """Attach ``handler`` and subscribe to every event type.

    Fills ``attached_handlers`` and ``sub_ids`` in place, so the caller can
    release what was set up before a failure. Every failure but a rejected
    token is raised as ``HomeAssistantConnectionError``.
    """
    for et in event_types:
        ws_client.add_event_handler(et, handler)
        attached_handlers.append(et)
    for et in event_types:
        try:
            sub_ids.append(await ws_client.subscribe_events(et))
        except (HomeAssistantCommandError, *NO_ANSWER_ERRORS) as e:
            raise HomeAssistantConnectionError(
                f"could not subscribe to {et} events: {e}"
            ) from e


async def _ws_cleanup(
    ws_client: Any,
    attached_handlers: list[str],
    sub_ids: list[int],
    handler: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    for et in attached_handlers:
        ws_client.remove_event_handler(et, handler)
    for sub_id in sub_ids:
        try:
            await ws_client.unsubscribe_events(sub_id)
        except (HomeAssistantConnectionError, OSError, TimeoutError) as e:
            logger.warning(
                "unsubscribe_events(%s) cleanup failed (subscription "
                "may leak until WS pool reconnects): %s",
                sub_id,
                e,
            )
        except HomeAssistantCommandTimeout:
            logger.warning(
                "unsubscribe_events(%s) cleanup timed out on WS "
                "round-trip; subscription may leak until WS pool "
                "reconnects",
                sub_id,
            )


async def _ws_wait_for_condition(
    client: Any,
    identifier: str,
    sample: Callable[[], Awaitable[Any]],
    *,
    event_types: tuple[str, ...],
    timeout: float,
    description: str,
    event_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> Any:
    """Subscribe to ``event_types``, then sample now and on each matching event.

    ``sample`` is the REST check that decides whether the wait succeeded: it
    returns a truthy value, or ``None`` to keep waiting. ``identifier`` is an
    entity_id, or a descriptor like ``automation[unique_id=...]`` for a wait
    that does not know it (#1395); without ``event_filter`` an event matches
    when its ``data["entity_id"]`` equals it.

    Returns ``sample``'s truthy value, or ``None`` on timeout. Raises
    ``HomeAssistantConnectionError`` when the WebSocket is not there or drops
    before ``sample`` succeeded, ``HomeAssistantAuthError`` for a rejected token.
    """
    ws_client = await _get_waiter_ws_client(client)
    nudge = asyncio.Event()

    def _default_filter(event: dict[str, Any]) -> bool:
        return bool((event.get("data") or {}).get("entity_id") == identifier)

    filter_fn = event_filter if event_filter is not None else _default_filter

    async def handler(event: dict[str, Any]) -> None:
        if filter_fn(event):
            nudge.set()

    # Track which handlers / subscriptions we actually attached so cleanup
    # is exact even if subscribe_events raises partway through.
    attached_handlers: list[str] = []
    sub_ids: list[int] = []
    try:
        await _ws_subscribe_all(
            ws_client, event_types, handler, attached_handlers, sub_ids
        )
        start = time.monotonic()
        while True:
            result = await sample()
            elapsed = time.monotonic() - start
            if result is not None:
                logger.debug(
                    "WS waiter: %s for %s resolved after %.2fs",
                    description,
                    identifier,
                    elapsed,
                )
                return result
            if elapsed >= timeout:
                logger.warning(
                    "WS waiter: %s for %s timed out after %ss",
                    description,
                    identifier,
                    timeout,
                )
                return None
            if not ws_client.is_connected:
                raise HomeAssistantConnectionError(
                    f"the WebSocket closed while waiting for {identifier}"
                )
            try:
                await asyncio.wait_for(
                    nudge.wait(),
                    timeout=min(timeout - elapsed, POLLING_BACKSTOP_INTERVAL),
                )
                nudge.clear()
            except TimeoutError:
                pass  # sample again without an event
    finally:
        await _ws_cleanup(ws_client, attached_handlers, sub_ids, handler)


# How long a write's state wait gives a new entity to become queryable.
REGISTER_TIMEOUT = 10.0


async def wait_for_entity_registered(
    client: Any,
    entity_id: str,
    timeout: float = REGISTER_TIMEOUT,
) -> bool:
    """
    Wait until an entity is registered and accessible via the state API.

    Used after config create/update operations to confirm the entity is queryable.
    Listens to ``state_changed`` and ``entity_registry_updated`` events on the
    WebSocket (see the module docstring).

    Args:
        client: HomeAssistantClient instance
        entity_id: Entity ID to wait for (e.g., 'automation.morning_routine')
        timeout: Maximum time to wait in seconds

    Returns:
        True if entity became accessible, False if timed out
    """

    async def sample() -> bool | None:
        try:
            state = await client.get_entity_state(entity_id)
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                return None
            logger.warning(f"Unexpected API error sampling {entity_id}: {e}")
            return None
        return True if state else None

    result = await _ws_wait_for_condition(
        client,
        entity_id,
        sample,
        # entity_registry_updated fires when the registry row is added,
        # state_changed when the state machine row hydrates. We watch both
        # so the post-event sample lands as soon as either side completes.
        event_types=("state_changed", "entity_registry_updated"),
        timeout=timeout,
        description="entity registration",
    )
    if result is True:
        return True
    logger.warning(f"Entity {entity_id} not registered within {timeout}s")
    return False


async def wait_for_entity_removed(
    client: Any,
    entity_id: str,
    timeout: float = 10.0,
) -> bool:
    """
    Wait until an entity is no longer accessible via the state API.

    Used after config delete operations to confirm the entity is gone. Listens
    to ``state_changed`` and ``entity_registry_updated`` removal events on the
    WebSocket (see the module docstring).

    Args:
        client: HomeAssistantClient instance
        entity_id: Entity ID to wait for removal
        timeout: Maximum time to wait in seconds

    Returns:
        True if entity was removed, False if timed out (entity still exists)
    """

    async def sample() -> bool | None:
        try:
            state = await client.get_entity_state(entity_id)
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                return True
            logger.warning(f"Unexpected API error sampling {entity_id} removal: {e}")
            return None
        # Falsy state == entity is gone from the state machine.
        return True if not state else None

    result = await _ws_wait_for_condition(
        client,
        entity_id,
        sample,
        event_types=("state_changed", "entity_registry_updated"),
        timeout=timeout,
        description="entity removal",
    )
    if result is True:
        return True
    logger.warning(f"Entity {entity_id} still exists after {timeout}s")
    return False


async def verify_entity_registered(
    client: Any, entity_id: str, response: dict[str, Any]
) -> None:
    """After a write that landed, wait for ``entity_id``'s state. One without a
    state is listed in ``no_state_yet``, with a ``hint``; when its registry entry
    is disabled, ``disabled_by`` says by whom, with what the entity's dialog says
    of it in place of the hint. Core
    never adds a disabled entry's entity, and an item created again under a
    removed one's id takes over its ``disabled_by``."""
    warnings: list[str] = []
    registered = await read_or_warn(
        wait_for_entity_registered(client, entity_id),
        None,
        warnings,
        f"{entity_id}'s state",
        after_write=True,
    )
    if registered is False:
        response.setdefault("no_state_yet", []).append(entity_id)
        domain = entity_id.partition(".")[0]
        entry = await read_or_warn(
            client._registry_entry(domain, entity_id),
            None,
            warnings,
            f"{entity_id}'s registry entry",
            after_write=True,
        )
        if entry and entry.get("disabled_by"):
            response["disabled_by"] = entry["disabled_by"]
            key = "ui.dialogs.entity_registry.editor.entity_disabled"
            if text := await frontend_text_after_write(client, key, warnings):
                warnings.append(f"{entity_id}: {text}")
        else:
            response["hint"] = (
                f"HA-MCP hint: read {entity_id} with ha_get_state before relying on it."
            )
    if warnings:
        response.setdefault("warnings", []).extend(warnings)


async def verify_entity_removed(
    client: Any, entity_id: str, response: dict[str, Any]
) -> None:
    """After a delete that succeeded, wait until ``entity_id`` is gone. One still
    there after the wait is listed in ``still_present``, with a ``hint``; a check
    Home Assistant fails is a warning, never a failed delete."""
    warnings: list[str] = []
    removed = await read_or_warn(
        wait_for_entity_removed(client, entity_id),
        None,
        warnings,
        f"{entity_id}'s state",
        after_write=True,
    )
    if removed is False:
        present = response.setdefault("still_present", [])
        present.append(entity_id)
        response["hint"] = (
            f"HA-MCP hint: check {', '.join(present)} with ha_get_state before "
            "retrying the delete."
        )
    if warnings:
        response.setdefault("warnings", []).extend(warnings)


async def _sample_state_change(
    client: Any,
    entity_id: str,
    expected_state: str | None,
    baseline: dict[str, str | None],
) -> dict[str, Any] | None:
    """Sample entity state for wait_for_state_change; returns state dict on match."""
    try:
        raw = await client.get_entity_state(entity_id)
    except HomeAssistantAPIError as e:
        logger.debug(f"API error sampling {entity_id} state: {e}")
        return None
    if not isinstance(raw, dict):
        return None
    current = raw.get("state")
    if expected_state is not None and current == expected_state:
        return raw
    if (
        expected_state is None
        and baseline["state"] is not None
        and current != baseline["state"]
    ):
        return raw
    if expected_state is None and baseline["state"] is None and current is not None:
        baseline["state"] = current
    return None


async def wait_for_state_change(
    client: Any,
    entity_id: str,
    expected_state: str | None = None,
    timeout: float = 10.0,
    initial_state: str | None = None,
) -> dict[str, Any] | None:
    """
    Wait until an entity's state changes (optionally to a specific value).

    Used after service calls to verify the operation took effect. Listens to
    ``state_changed`` events on the WebSocket (see the module docstring).

    Args:
        client: HomeAssistantClient instance
        entity_id: Entity to monitor
        expected_state: If set, wait for this specific state value.
                        If None, wait for any change from initial_state.
        timeout: Maximum time to wait in seconds
        initial_state: The state before the operation. If None, it will be
                       fetched automatically.

    Returns:
        The entity state dict if the change was detected, None if timed out
    """
    if initial_state is None:
        try:
            raw_initial = await client.get_entity_state(entity_id)
            if isinstance(raw_initial, dict):
                initial_state = raw_initial.get("state")
        except HomeAssistantAPIError:
            logger.debug(
                f"Could not fetch initial state for {entity_id} — will detect any change"
            )
        except (HomeAssistantConnectionError, HomeAssistantAuthError) as e:
            logger.warning(
                f"Connection/auth error fetching initial state for {entity_id}: {e}"
            )
            raise

    # Mutable closure cell so the sampler can adopt the first observed state
    # as the baseline when the initial fetch failed.
    baseline: dict[str, str | None] = {"state": initial_state}

    async def sample() -> dict[str, Any] | None:
        return await _sample_state_change(client, entity_id, expected_state, baseline)

    result = await _ws_wait_for_condition(
        client,
        entity_id,
        sample,
        event_types=("state_changed",),
        timeout=timeout,
        description="state change",
    )
    if isinstance(result, dict):
        return result
    logger.warning(f"Entity {entity_id} state did not change within {timeout}s")
    return None


async def wait_for_state_attributes(
    client: Any,
    entity_id: str,
    expected: dict[str, Any],
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Wait until an entity's state attributes hold every ``expected`` value.

    For a change that moves attributes and not the state, such as the home
    zone's location. Same event-then-sample loop as ``wait_for_state_change``;
    returns the state dict, or None when the attributes did not get there.
    """

    async def sample() -> dict[str, Any] | None:
        try:
            raw = await client.get_entity_state(entity_id)
        except HomeAssistantAPIError as e:
            logger.debug(f"API error sampling {entity_id} attributes: {e}")
            return None
        if not isinstance(raw, dict):
            return None
        state: dict[str, Any] = raw
        attributes = state.get("attributes")
        if isinstance(attributes, dict) and all(
            attributes.get(key) == value for key, value in expected.items()
        ):
            return state
        return None

    result = await _ws_wait_for_condition(
        client,
        entity_id,
        sample,
        event_types=("state_changed",),
        timeout=timeout,
        description="attribute change",
    )
    return result if isinstance(result, dict) else None


async def _discover_automation_sample(
    client: Any,
    unique_id: str,
    captured: dict[str, str | None],
) -> str | None:
    """Sample get_states() looking for an automation whose attributes.id matches unique_id."""
    if captured["entity_id"] is not None:
        return captured["entity_id"]
    try:
        states = await client.get_states()
    except HomeAssistantAPIError as e:
        logger.debug(f"API error sampling get_states() for unique_id {unique_id}: {e}")
        captured["last_api_error"] = str(e)
        return None
    for state in states:
        entity_id = state.get("entity_id")
        if not isinstance(entity_id, str) or not entity_id.startswith("automation."):
            continue
        if state.get("attributes", {}).get("id") == unique_id:
            return entity_id
    return None


def _automation_event_filter(
    event: dict[str, Any],
    unique_id: str,
    captured: dict[str, str | None],
) -> bool:
    """Filter state_changed events to those matching an automation by unique_id.

    Defensive isinstance guards mirror the sample() callback — the WS dispatcher
    swallows handler exceptions broadly, so a malformed payload reaching
    .startswith would silently fail to nudge and the wait would time out.
    """
    data = event.get("data") or {}
    evt_entity = data.get("entity_id")
    if not isinstance(evt_entity, str) or not evt_entity.startswith("automation."):
        return False
    new_state = data.get("new_state") or {}
    attrs = new_state.get("attributes") if isinstance(new_state, dict) else None
    if not isinstance(attrs, dict) or attrs.get("id") != unique_id:
        return False
    # Guard against last-writer-wins collision (HA forbids duplicate unique_id,
    # but don't coin-flip silently if it ever happens).
    if captured["entity_id"] is None:
        captured["entity_id"] = evt_entity
    elif captured["entity_id"] != evt_entity:
        logger.warning(
            "Duplicate automation match for unique_id %s: %s already captured, ignoring %s",
            unique_id,
            captured["entity_id"],
            evt_entity,
        )
    return True


async def wait_for_automation_entity_by_unique_id(
    client: Any,
    unique_id: str,
    timeout: float = 6.0,
) -> str | None:
    """
    Discover the entity_id assigned to a newly-created automation by unique_id.

    Used after ``POST /config/automation/config/{unique_id}`` to resolve the
    ``automation.<slug>`` entity_id Home Assistant assigned. Listens to
    ``state_changed`` events filtered to ``automation.*`` entities whose
    ``new_state.attributes.id`` equals ``unique_id`` — HA's
    ``BaseAutomationEntity.capability_attributes`` exposes ``unique_id`` as
    ``CONF_ID`` on every emit, so the first state event for a fresh
    automation carries the match. See the module docstring and #1395.

    Args:
        client: HomeAssistantClient instance
        unique_id: The unique_id passed to ``POST /config/automation/config/{unique_id}``
        timeout: Maximum time to wait in seconds

    Returns:
        The discovered entity_id (e.g. ``"automation.morning_routine"``)
        or ``None`` on timeout.
    """
    # Mutable cells shared between sample and event_filter.
    # ``entity_id``: stashes the discovered entity_id when filter sees a match.
    # ``last_api_error``: tracks REST failures for the timeout warning.
    captured: dict[str, str | None] = {"entity_id": None, "last_api_error": None}

    async def sample() -> str | None:
        return await _discover_automation_sample(client, unique_id, captured)

    def event_filter(event: dict[str, Any]) -> bool:
        return _automation_event_filter(event, unique_id, captured)

    result = await _ws_wait_for_condition(
        client,
        identifier=f"automation[unique_id={unique_id}]",
        sample=sample,
        event_types=("state_changed",),
        timeout=timeout,
        description="automation entity discovery",
        event_filter=event_filter,
    )
    if isinstance(result, str):
        return result
    # `_ws_wait_for_condition` already logged the generic "timed out" warning
    # before returning None; just surface the discovery-specific signal when
    # REST sampling was wedged the whole budget so operators can distinguish
    # "automation never published" from "REST channel down."
    if captured["last_api_error"] is not None:
        logger.warning(
            "Automation discovery for unique_id %s timed out with every "
            "REST sample failing; last error: %s",
            unique_id,
            captured["last_api_error"],
        )
    return None
