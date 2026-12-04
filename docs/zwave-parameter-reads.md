# Z-Wave configuration parameter reads

`ha_manage_radio(radio="zwave", ...)` reads configuration parameters with
Home Assistant's own `zwave_js` WebSocket commands. It never creates or enables
parameter entities. An administrator's HA connection is required by those
commands.

Pass a Home Assistant `device_id` in `data`: the `id` field of a row from
`ha_get_device(integration="zwave_js")`, or the `device_id` of an entity from
`ha_get_entity`, a disabled one included. A parameter entity is not required.
Bare node numbers are not accepted: device IDs disambiguate nodes across
multiple Z-Wave controllers.

## Examples

List all cached parameters across endpoints, keyed by HA's value IDs, with
their metadata (type, label, description, min/max, default, unit, states and
readable/writeable flags when supplied), value and `configuration_value_type`:

```python
ha_manage_radio(radio="zwave", command="zwave_js/get_config_parameters",
                data={"device_id": "example_device_id"})
```

Ask the device for full root parameter 3, including one missing from the
cache:

```python
ha_manage_radio(radio="zwave", command="zwave_js/get_raw_config_parameter",
                data={"device_id": "example_device_id", "property": 3})
```

## Freshness and limits

- `zwave_js/get_config_parameters` reads `node.get_configuration_values()`;
  it does not send a device request. The API supplies no last-read
  timestamp, so cache age is unknown. An asleep or unavailable node may still
  have cached values. A partial parameter's `property_key` is the bit mask
  Z-Wave JS advertises, and its value is already decoded.
- `zwave_js/get_raw_config_parameter` awaits the Z-Wave client's raw read on
  endpoint 0; the server invokes Configuration CC `get`. Its schema accepts
  only `device_id` and `property`, so other endpoints and partial parameters
  are read from the cache. It returns the value alone; the metadata is in the
  cached listing.
- A `zwave_js/get_raw_config_parameter` read that times out means the command
  did not answer before the wait expired; it changed nothing, but its Get may
  still be queued until the node wakes. Wake or check the node and let that
  queued request finish before retrying. An HA
  `unknown_error` on the raw read also produces no value: verify parameter
  support and node availability, and inspect HA logs if it persists.
