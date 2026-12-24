"""Page or summarize Core's compact history in the recorder executor."""

from __future__ import annotations

import importlib.util
import zlib
from collections.abc import Callable
from datetime import datetime
from functools import cache, partial
from typing import TYPE_CHECKING, Any
from zipimport import zipimporter

import voluptuous as vol

from .bundled_server import BUNDLE
from .component_command import ComponentCommand
from .core_contract import validate_request

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .websocket_api.seam import PreSerializedResult


class _HistoryBundleError(ImportError):
    """The installed component cannot load its bundled history helper."""


@cache
def _summarize_states() -> Callable[..., dict[str, Any]]:
    """Read the stdlib-only helper without unpacking the embedded server."""
    loader = zipimporter(str(BUNDLE / "server.whl" / "ha_mcp"))
    # An update replaces the wheel before the restart; zipimport still holds the
    # old wheel's directory if anything read it in this process.
    loader.invalidate_caches()
    spec = loader.find_spec(f"{__package__}._bundled.ha_mcp.history_summary")
    if spec is None:
        raise ImportError("The bundled server wheel is missing history_summary.py")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    summarize: Callable[..., dict[str, Any]] = module.summarize_states
    return summarize


def _page(
    entity_id: str, rows: list[dict[str, Any]], *, msg: dict[str, Any], start: float
) -> tuple[str, dict[str, Any]]:
    if (until := msg.get("summary_until")) is not None:
        # Core can answer past the clock reading the summary ends at.
        rows = [row for row in rows if row["lu"] < until]
        try:
            summarize = _summarize_states()
        except (ImportError, OSError, SyntaxError, zlib.error) as err:
            raise _HistoryBundleError(
                f"Cannot load the history summary from server.whl: {err}"
            ) from err
        data: dict[str, Any] = {"summary": summarize(rows, start, until, msg["limit"])}
    else:
        offset, limit = msg["offset"], msg["limit"]
        if msg["order"] == "asc":
            page = rows[offset : offset + limit]
        else:
            end = max(0, len(rows) - offset)
            page = rows[max(0, end - limit) : end][::-1]
        data = {"states": page, "total_count": len(rows)}
    data["first"] = rows[0]["lu"] if rows else None
    return entity_id, data


def _encoded(msg: dict[str, Any], result: dict[str, Any]) -> bytes:
    from homeassistant.components.websocket_api import messages
    from homeassistant.helpers.json import json_bytes

    payload: bytes = json_bytes(messages.result_message(msg["id"], result))
    return payload


def _read_encoded(hass: HomeAssistant, msg: dict[str, Any]) -> bytes:
    """Read and encode in the recorder executor, as Core's history command does."""
    return _encoded(msg, {"entities": _read(hass, msg)})


def _read(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    from homeassistant.components.recorder import history
    from homeassistant.util import dt as dt_util

    params = dict(msg["query"])
    start = datetime.fromisoformat(params.pop("start_time"))
    end = datetime.fromisoformat(params.pop("end_time"))
    ids = params.pop("entity_ids")
    if start > dt_util.utcnow():
        return {}
    page = partial(_page, msg=msg, start=start.timestamp())
    return dict(
        history.get_significant_states_serialized(
            hass, start, end, ids, **params, serialize=page
        )
    )


async def _history_page(
    hass: HomeAssistant, msg: dict[str, Any]
) -> PreSerializedResult:
    from homeassistant.core import valid_entity_id
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.recorder import get_instance

    from .websocket_api.seam import PreSerializedResult

    query = msg["query"]
    contract = validate_request(hass, "history/history_during_period", query)
    if (
        not contract.get("valid")
        or not query["entity_ids"]
        or any(
            not hass.states.get(entity_id) and not valid_entity_id(entity_id)
            for entity_id in query["entity_ids"]
        )
    ):
        # No pages: the server asks Core's own command and returns its answer,
        # the refusal with its code, or an empty history for no entities.
        return PreSerializedResult(payload=_encoded(msg, {}))
    try:
        payload = await get_instance(hass).async_add_executor_job(
            _read_encoded, hass, msg
        )
    except _HistoryBundleError as err:
        from .repairs import create_informational_issue

        create_informational_issue(hass, "package", str(err))
        raise HomeAssistantError(str(err)) from err
    return PreSerializedResult(payload=payload)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="history_page",
        schema={
            vol.Required("query"): dict,
            vol.Required("limit"): vol.All(int, vol.Range(min=1, max=1000)),
            vol.Required("offset"): vol.All(int, vol.Range(min=0)),
            vol.Required("order"): vol.In(("asc", "desc")),
            vol.Optional("summary_until"): float,
        },
        handler=_history_page,
    ),
)
