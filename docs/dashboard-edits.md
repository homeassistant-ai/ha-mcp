# Dashboard edits

`ha_config_set_dashboard` supports full configuration replacement, Python
transforms, and structured patches. Existing calls still work. All modes
keep the tool's backup, best-practice, and optional screenshot behavior.

## Structured patches

Read the dashboard with `ha_config_get_dashboard`, then pass its `config_hash`
and a list of operations:

```json
{
  "url_path": "my-dashboard",
  "config_hash": "<hash from the latest read>",
  "patch": [
    {"op": "test", "path": "/views/0/title", "value": "Home"},
    {"op": "replace", "path": "/views/0/title", "value": "Living room"},
    {"op": "add", "path": "/views/0/cards/-", "value": {"type": "tile", "entity": "light.living_room"}}
  ]
}
```

Supported operations are `add`, `remove`, `replace`, and `test`, with at most
100 operations per request. Paths use JSON Pointer: escape `~` as `~0` and `/`
as `~1`; use `-` to append to an array. Operations run in order, so deleting an
array entry shifts later indices. If one operation fails, the whole patch is
rejected before saving. Values, including card templates and JavaScript strings, stay
literal. `move` and `copy` are not supported.

Use patches for known locations and Python transforms for loops or pattern-based
changes. Supply at most one of `patch`, `python_transform`, or `config`: choose
one for dashboard-content changes, and omit all three for metadata-only calls.
Patches, Python transforms and full replacements of an existing dashboard with a
saved config require a hash; a full replacement may instead set
`force_replace=true` to overwrite deliberately (a supplied hash is still checked).
When creating a new dashboard, a supplied
hash is ignored because no prior config exists; this matches legacy behavior.
An existing dashboard with no saved config still rejects a supplied hash.
A stale hash rejects the configuration change. Read the dashboard again before
retrying. A patch that changes nothing does not save or emit a dashboard update.

`patch` and `python_transform` requests cannot include dashboard metadata (`title`,
`icon`, `require_admin`, `show_in_sidebar`, `set_default`); the tool rejects that
combination before editing the dashboard.
Update metadata in a separate `ha_config_set_dashboard` call without `patch`,
`config`, or `python_transform`.

## Native Home Assistant support

With HA MCP Tools installed, storage dashboard
edits use Home Assistant's own Lovelace API in-process. Structured patches combine
loading, hash comparison, editing, saving, and readback in one WebSocket command.
Python still runs in HA-MCP's existing sandbox; its final comparison, save,
and readback use the same native command. It works without
the File & YAML Tools entry.

An external server without the component uses Core's WebSocket path for
edits, including structured patches. A failed or malformed handshake stops
the edit before saving. A component of another version than the server calls
for an update. If Core has the entry but has yet to register the commands after a
restart, try again within 60 seconds. See
[component compatibility](agents/custom-component.md#compatibility) for
discovery and the optional legacy behaviour.

The native command compares the loaded configuration and begins Core's save
without yielding between them. It preserves Core's cache invalidation and update
event. A later dashboard editor can still overwrite that change. Readback returns
the current configuration hash, which can reflect such a later edit.

The native command never automatically retries an ambiguous dispatched write.
An interrupted save or an unrecognized legacy save error reports an unknown
outcome. Read the dashboard to check whether the change took effect.
`write_committed` describes the overall tool call: `true` means at least
one write was acknowledged, `false` means no write was made, and `null` means
the outcome is unknown. `post_write_verified` shows whether the dashboard
configuration was read back successfully; `config_hash` is null when it was not.
These fields are returned for successful full replacements on either backend.

A full replacement can update sidebar metadata or create a dashboard before
saving its config. If the config phase fails after that earlier write,
`write_committed` remains `true`, while `dashboard_created`/`metadata_updated`
identify what already succeeded. `config_write_committed` separately records
whether the config write succeeded (`true`), did not happen (`false`), or has an
unknown outcome (`null`). In this case `reason` describes the config failure;
`reason="write_outcome_unknown"` with `write_committed=true` and
`config_write_committed=null` means the earlier registry write succeeded but
the config outcome is unknown. Read the dashboard before retrying either part.

A successful API save does not guarantee durable disk storage: Core logs
some persistence errors.
YAML dashboards remain protected. An edit that drops a strategy dashboard's
strategy is Home Assistant's "Take control": the first call is refused with the
notice Home Assistant shows for it, and `take_control=True` confirms it once
the user accepts. It needs the `ha_mcp_tools` component.

## Card checks

After a config save the component creates the dashboard's cards the way the
frontend does, custom cards included, and reports what the frontend would show
as an error. A custom card may be split into several files: the ones it imports
from its own folder are loaded with it, and its visual editor when it asks for
it. A card whose files import each other is not loaded. When some cards were not
checked, for example because the save's time or memory budget ran out, the save
says how many, why, and where the first of them is. When no card could be
checked, it says that instead. The memory is measured between cards. A custom
card that creates the cards in it itself, such as stack-in-card, makes all of
them in one step, so on a nearly full page it can still run out of memory, and
the save may not say so.

The checker stays loaded for a minute or two after its last use, so the next
edit is faster, and then gives its memory back. `card_check_hold_minutes` (0 to
60) sets another time for a longer pause between two edits, and 0 gives the
memory back with the save. It closes earlier when an HA-MCP entry unloads.

To save the memory altogether, turn off **Check dashboard cards after a save**
in the settings page's Server Settings tab (`HAMCP_DASHBOARD_CARD_CHECK=false`).
A save then says that the check is turned off. Describing a card still loads it.
