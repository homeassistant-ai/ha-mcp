"""A Forecast.Solar config entry with one plane, for config-subentry tests.

Forecast.Solar is in-tree, needs no credentials and has a subentry flow, but a
set-up entry fetches a forecast from api.forecast.solar. Here the plane reads
its declination from a sensor without a state (sun's elevation sensor, which
Home Assistant registers disabled): the setup reads the sensors before it calls
the API, so it stops there and retries, while the entry's options and subentry
flows work as on a loaded entry.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

_SOURCES = {"declination_source": "sensor"}
_PLANE = {
    "coordinates": {"latitude": 52.0, "longitude": 5.0},
    "declination_sensor": "sensor.sun_solar_elevation",
    "azimuth": 180,
    "modules_power": 1000,
}


@asynccontextmanager
async def forecast_solar_entry(
    ha_client: Any, *, more_planes: bool = False
) -> AsyncIterator[str]:
    """A Forecast.Solar entry, removed on exit; yields its id.

    ``more_planes`` stores a made-up API key: without one, Forecast.Solar
    refuses a second plane.
    """
    step = await ha_client.start_config_flow("forecast_solar")
    for answers in (_SOURCES, _PLANE):
        step = await ha_client.submit_config_flow_step(step["flow_id"], answers)
    assert step.get("type") == "create_entry", step
    entry = step["result"]
    entry_id: str = entry["entry_id"]
    try:
        # With a state, the sensor would let the setup go on to the API.
        assert entry["error_reason_translation_key"] == "sensor_no_state", entry
        if more_planes:
            form = await ha_client.start_options_flow(entry_id)
            done = await ha_client.submit_options_flow_step(
                form["flow_id"], {"api_key": "0" * 16}
            )
            assert done.get("type") == "create_entry", done
        yield entry_id
    finally:
        await ha_client.delete_config_entry(entry_id)
