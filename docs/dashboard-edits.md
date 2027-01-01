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
saved config require a hash (an [edit of one view](#editing-one-view) takes that
view's `config_version` instead); a full replacement may instead set
`force_replace=true` to overwrite deliberately (a supplied hash is still checked).
When creating a new dashboard, a supplied
hash is ignored because no prior config exists; this matches legacy behavior.
An existing dashboard with no saved config still rejects a supplied hash.
A stale hash rejects the configuration change. Read the dashboard again before
retrying. A patch that changes nothing does not save or emit a dashboard update.

`patch` and `python_transform` requests for the whole dashboard cannot include
dashboard metadata (`title`, `icon`, `require_admin`, `show_in_sidebar`,
`set_default`); the tool rejects that combination before editing the dashboard.
Update metadata in a separate `ha_config_set_dashboard` call without `patch`,
`config`, or `python_transform`.

## Editing one view

`config_hash` covers the whole dashboard, so a change to any view makes it
stale. An edit of one view is checked against that view alone. It needs the
`ha_mcp_tools` component and Home Assistant 2027.1 or newer, whose own dashboard
tools read and save the view.

Read the view with `ha_config_get_dashboard(url_path=..., view_index=1)`. The
reply lists every view with its `index` and `config_version`, and `view_config`
holds the full config of the view asked for. Then call `ha_config_set_dashboard`:

| Edit | Parameters |
|---|---|
| Replace | `view_index`, `config_version`, `config` (the view's full config) |
| Transform | `view_index`, `config_version`, `python_transform` (`config` is the view) |
| Delete | `view_action="delete"`, `view_index`, `config_version` |
| Add after the last view | `view_action="save"`, `config` |

```json
{
  "url_path": "my-dashboard",
  "view_index": 1,
  "config_version": "<version of view 1 from the latest read>",
  "python_transform": "config['title'] = 'Living room'"
}
```

The reply's `views` has the new version of every view, for the next edit. The
version is a short hash of the view's config, and Home Assistant compares it
with the view now at that index. After a view before it was added or deleted,
another view sits there: the edit is refused as "changed or moved", or as "has no
view with index" when the index is gone, unless that view's config is identical.
Adding a view checks no version, so `config_version` without `view_index` is
refused before anything is sent. `patch` is not taken; `config_hash` and the
dashboard's own settings (`title`, `icon` and the like) are ignored with a
warning, and the view is still saved.

Home Assistant edits single views only of storage dashboards that have an entry
in its dashboard list. For a YAML dashboard, one generated from a strategy, or
the built-in dashboard without such an entry, its refusal is returned.

Home Assistant compares the version and replaces the dashboard it holds without
a pause between the two, so another save cannot slip in there. It takes no lock:
a save of the whole dashboard sent from an older copy, such as an open
dashboard editor, still overwrites the view.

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
